/**
 * The source list of a panel's own place (`knowledge.source.list`), read once for every
 * control that needs it: the Library's facet panel takes the fields its sources declare,
 * the live source picker its connected sources.
 */
import { useCallback, useEffect, useState } from "react";
import { listKnowledgeSources } from "../api/knowledgeSources";
import type { KnowledgeSourceList } from "./knowledgeSources";

export type PlaceSourcesRead =
  | { status: "loading" }
  | { status: "error"; error: unknown }
  | { status: "ready"; list: KnowledgeSourceList };

const LOADING: PlaceSourcesRead = { status: "loading" };

const placeKey = (org: string, namespace: string) => `${org}\n${namespace}`;

/** The source list of `namespace` in `org`, and `retry`, which reads it again. Loading
 *  until the read of this org and place answers, so a list read for another never shows;
 *  not read while `off`. */
export function usePlaceSources(
  org: string,
  namespace: string,
  off: boolean,
): { read: PlaceSourcesRead; retry: () => void } {
  const [state, setState] = useState<{ key: string; read: PlaceSourcesRead } | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (off) return;
    const ctrl = new AbortController();
    const key = placeKey(org, namespace);
    setState({ key, read: LOADING });
    listKnowledgeSources({ org, namespace }, { signal: ctrl.signal }).then(
      (list) => {
        if (!ctrl.signal.aborted) setState({ key, read: { status: "ready", list } });
      },
      (error: unknown) => {
        if (!ctrl.signal.aborted) setState({ key, read: { status: "error", error } });
      },
    );
    return () => ctrl.abort();
  }, [org, namespace, off, attempt]);
  return {
    read: state?.key === placeKey(org, namespace) ? state.read : LOADING,
    retry: useCallback(() => setAttempt((n) => n + 1), []),
  };
}
