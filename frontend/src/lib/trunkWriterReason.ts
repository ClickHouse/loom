// Kept out of `trunkRepository.ts`, which the shell loads on every page: `callReason` loads
// only with the pages that use it.
import { useCallback } from "react";
import { needsMaintainer } from "./callReason";
import { useWriterReason } from "./namespaceRole";

/** `useWriterReason` beside a repository's trunk code namespace `trunk` (`repository` its
 *  `owner/name`). A repository grants no writer: a write on its trunk needs its maintainer,
 *  and one in another namespace keeps that namespace's reason. With `trunk` "" it is
 *  `useWriterReason`. */
export function useTrunkWriterReason(trunk: string, repository: string): (namespace: string) => string | null {
  const writerReason = useWriterReason();
  return useCallback(
    (ns: string) => {
      const r = writerReason(ns);
      return r !== null && trunk !== "" && ns === trunk ? needsMaintainer(repository) : r;
    },
    [writerReason, trunk, repository],
  );
}
