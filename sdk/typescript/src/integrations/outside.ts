/**
 * A framework's write of text it hands in, declared as from outside Loom once the server
 * refuses it for declaring nothing (the twin of `loom.integrations._outside`).
 *
 * A bot's `memory.set` is refused 422 `derivation_required` when its token's run read nothing
 * in Loom and the write declares nothing. An adapter cannot tell where the framework's text
 * came from, but a run that read nothing in Loom took none of it from Loom, so the write goes
 * once more with `labels: []`. A server that never refuses it is never sent the field, so one
 * that predates labels is never asked to apply them.
 */

import { ValidationError } from "../errors.js";

/**
 * A refusal for declaring nothing after reading nothing: it names no namespace the run read and
 * no setting of the target, such as `label_person_writes`, whose refusal a declaration of outside
 * content does not answer.
 */
function undeclared(error: unknown): boolean {
  if (!(error instanceof ValidationError)) return false;
  const { reason, namespaces, setting } = error.detail;
  return reason === "derivation_required" && !(Array.isArray(namespaces) && namespaces.length > 0) && !setting;
}

/** `send(body)`, sent once more with `labels: []` when it is refused for declaring nothing after reading nothing. */
export async function writeFromOutside<B extends object, T>(
  body: B,
  send: (body: B & { labels?: string[] }) => Promise<T>,
): Promise<T> {
  try {
    return await send(body);
  } catch (error) {
    if (!undeclared(error)) throw error;
  }
  return send({ ...body, labels: [] });
}
