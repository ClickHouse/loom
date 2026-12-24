import { boundedSignal } from "../../api";

// The request client skips its timeout when the caller supplies a signal.
export function queueReadSignal(signal: AbortSignal): AbortSignal {
  const timeout = boundedSignal();
  if (!timeout || signal.aborted) return signal;
  if (timeout.aborted) return timeout;
  const read = new AbortController();
  for (const source of [signal, timeout]) {
    source.addEventListener("abort", () => read.abort(source.reason), { once: true, signal: read.signal });
  }
  return read.signal;
}
