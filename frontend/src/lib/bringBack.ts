import { clearMemoryExpiry, type Identity, restoreMemory } from "../api";

/** Bring back a memory that was deleted, retired or expired. One `pastExpiry` is live until
 *  the expiry sweep deletes it: clearing its expiry brings it back, and touches nothing
 *  once it is deleted. */
export async function bringBack(
  writer: Identity,
  key: string,
  { user_id, session_id, if_superseded_by }: { user_id: string; session_id: string; if_superseded_by?: string },
  pastExpiry = false,
): Promise<{ restored: boolean; expired?: boolean }> {
  const session = { user_id, session_id };
  if (pastExpiry && (await clearMemoryExpiry(writer, key, session)).touched) return { restored: true };
  return restoreMemory(writer, key, { ...session, if_superseded_by });
}
