import { ApiError } from "./errors";

/** An absent op is a stated result, never an error banner. The transport answers an op
 *  this deployment does not serve with 404, or with an unknown-op code. */
export function isOpAbsent(err: unknown): boolean {
  if (!(err instanceof ApiError)) return false;
  if (err.status === 404 || err.status === 405) return true;
  return /^(UNKNOWN_OP|OP_NOT_FOUND|NOT_FOUND|UNKNOWN_OPERATION)$/.test(err.code);
}
