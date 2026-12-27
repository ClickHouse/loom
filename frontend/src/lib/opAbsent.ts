import { ApiError } from "./errors";

/** An absent op is a stated result, never an error banner. A server answers an op it does
 *  not serve with `UNKNOWN_OP`; a server a release behind, and any server for a path or a
 *  method its routes lack, answers a 404 or 405 that carries no code. A 404 with any other
 *  code is the answer of an op the server serves: a missing org, namespace or row. */
export function isOpAbsent(err: unknown): boolean {
  if (!(err instanceof ApiError)) return false;
  if (err.code === "UNKNOWN_OP") return true;
  return (err.status === 404 || err.status === 405) && err.code === "";
}
