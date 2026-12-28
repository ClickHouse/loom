import { useState } from "react";
import type { BadgeState } from "@clickhouse/click-ui/Badge";
import { OPEN_TRANSFER, getTransfer, type Transfer } from "../../api/instance";
import { useAbortableEffect } from "../../lib/hooks";
import { humanizeError } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";

export const STATUS_STATE: Partial<Record<Transfer["status"], BadgeState>> = {
  ready: "success",
  done: "success",
  expired: "warning",
  failed: "danger",
};

// How often a transfer that runs is read again: the list's rows and a dialog's own.
export const POLL_MS = 3000;

/** A 4xx other than a timeout or a rate limit: reading again gets the same answer. */
const refusedForGood = (e: unknown): boolean =>
  e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 429;

/** The transfer a dialog asked for and what reading it again found. */
export interface WatchedTransfer {
  current: Transfer | null;
  started: (t: Transfer) => void;
  error: string | null;
  setError: (e: string | null) => void;
  running: boolean;
}

/** A transfer this dialog asked for, read again until it ends: a read that failed is
 *  counted, so the next one is scheduled, and a refusal that will not change stops them. */
export function useTransfer(): WatchedTransfer {
  const [current, setCurrent] = useState<Transfer | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [failedReads, setFailedReads] = useState(0);
  const [lost, setLost] = useState(false);
  const running = current !== null && OPEN_TRANSFER.has(current.status) && !lost;
  useAbortableEffect(
    (signal, live) => {
      if (!running || !current) return;
      const timer = setTimeout(() => {
        getTransfer(current.id, signal)
          .then((t) => {
            if (!live()) return;
            setCurrent(t);
            setError(null);
          })
          .catch((e) => {
            if (!live()) return;
            setError(humanizeError(e));
            if (refusedForGood(e)) setLost(true);
            else setFailedReads((n) => n + 1);
          });
      }, POLL_MS);
      signal.addEventListener("abort", () => clearTimeout(timer));
    },
    [current, failedReads, running],
  );
  const started = (t: Transfer) => {
    setCurrent(t);
    setLost(false);
  };
  return { current, started, error, setError, running };
}
