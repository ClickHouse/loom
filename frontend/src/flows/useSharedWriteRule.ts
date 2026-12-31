import { useState } from "react";
import { getNamespace } from "../api";
import { useAbortableEffect } from "../lib/hooks";
import { notAPerson, reviewOn, reviewReadSignal } from "../lib/reviewPolicy";
import { useStore } from "../lib/state";

type WriteRule = "direct" | "review" | "unknown";

/** The destination decides whether this caller can write shared content directly.
 *  If the rule cannot be read the server still checks the write. */
export function useSharedWriteRule(org: string, namespace: string): WriteRule | "checking" {
  const who = useStore((s) => s.whoami);
  const [read, setRead] = useState<{ org: string; namespace: string; caller: typeof who; rule: WriteRule }>();
  useAbortableEffect(
    async (signal, live) => {
      if (!live()) return;
      setRead(undefined);
      if (!namespace) return;
      const row = await getNamespace({ org, namespace }, { signal: reviewReadSignal(signal) }).catch(() => null);
      if (!live()) return;
      const held =
        (reviewOn(row?.writer_proposals) && !row?.writer_proposals_exempt) ||
        (notAPerson(who) && reviewOn(row?.review_policy));
      setRead({ org, namespace, caller: who, rule: held ? "review" : row ? "direct" : "unknown" });
    },
    [org, namespace, who],
  );
  if (!namespace) return "unknown";
  return read && read.org === org && read.namespace === namespace && read.caller === who ? read.rule : "checking";
}
