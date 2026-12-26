import { useEffect, useRef } from "react";

/** Whether the clock passed `expiresAt`, Unix seconds; null never expires. */
export const expired = (expiresAt: number | null) => expiresAt !== null && Date.now() >= expiresAt * 1000;

/** Checks each second whether the clock passed `expiresAt` and calls `onExpire` when it
 *  has: the dialog that holds the preview discards it there. A save checks `expired`
 *  itself, for a click that lands before the timer ran. */
export function usePreviewExpiry(expiresAt: number | null, onExpire: () => void): void {
  const expire = useRef(onExpire);
  expire.current = onExpire;
  useEffect(() => {
    if (expiresAt === null) return;
    const timer = setInterval(() => {
      if (expired(expiresAt)) expire.current();
    }, 1000);
    return () => clearInterval(timer);
  }, [expiresAt]);
}
