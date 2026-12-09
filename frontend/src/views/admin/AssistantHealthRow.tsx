import { useEffect, useState } from "react";
import { Alert } from "../../components/ui";
import { healthProblems } from "../../components/ProblemsBanner";
import { settingUp } from "../../lib/assistantDock";
import { hasPlatformAdminClaim } from "../../lib/role";
import { sharedHealth } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";
import { readAssistantCheck, type AssistantCheck } from "../assistant/readiness";

const SAID: Record<AssistantCheck, string> = {
  ready: "The assistant is ready.",
  not_configured: "The native assistant is disabled (LOOM_ASSISTANT_ENABLED).",
  failing: "The native assistant cannot answer. Check its provider configuration in Health.",
  token_state:
    "The native assistant cannot answer yet: this server has not read its token revocation list or signing keys from ClickHouse recently. This clears once it does.",
};

/**
 * Health's Assistant row: this server's readiness check for the assistant and, when
 * `/v1/health` lists the assistant's problem, its message, which names the reason, in
 * place of the generic line, and its fix (not for an out-of-date token state, which the
 * row's own line says in full: the fix leads with the provider configuration).
 * A platform admin sees it whenever readiness can be read; anyone else only while the
 * assistant cannot answer, its configuration failing or its token state out of date. The
 * assistant panel's "see Health" links land on it (`data-focus-key="health-assistant"`);
 * while its read is in flight it marks itself pending, so the arrival waits for it rather
 * than for a timeout.
 */
export function AssistantHealthRow() {
  const whoami = useStore((s) => s.whoami);
  const platform = hasPlatformAdminClaim(whoami);
  const [check, setCheck] = useState<AssistantCheck | null | "reading">("reading");
  const [problem, setProblem] = useState<{ message: string; fix: string } | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    void readAssistantCheck(ctl.signal).then((c) => {
      if (!ctl.signal.aborted) setCheck(c);
    });
    sharedHealth()
      .then((h) => {
        const p = h ? healthProblems(h).find((x) => x.code === "assistant_service_failing") : undefined;
        if (!ctl.signal.aborted) setProblem(p ? { message: p.message, fix: p.fix } : null);
      })
      .catch(() => {
        /* no fix sentence: the row says what readiness says */
      });
    return () => ctl.abort();
  }, []);
  if (check === "reading") return <span data-focus-pending="health-assistant" hidden />;
  if (check === null) return null;
  const shown = platform || settingUp(check);
  if (!shown) return null;
  const failing = check === "failing" ? problem : null;
  return (
    <section data-focus-key="health-assistant" tabIndex={-1} className="mb-5" aria-label="Assistant">
      <Alert
        state={check === "ready" ? "success" : "warning"}
        text={
          <>
            <strong>Assistant:</strong> {failing?.message || SAID[check]}
            {failing?.fix && <span className="block mt-1 break-words">{failing.fix}</span>}
          </>
        }
      />
    </section>
  );
}
