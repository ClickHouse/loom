import { boundedSignal } from "../../api";

// The request client skips its timeout when the caller supplies a signal.
export function queueReadSignal(signal: AbortSignal): AbortSignal {
  const timeout = boundedSignal();
  return timeout ? AbortSignal.any([signal, timeout]) : signal;
}
