import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { MyNamespaceEntry } from "../api";
import { humanizeError } from "../lib/errorWords";

/** Whether a namespace reaches the caller's agent sessions, from its `namespace.list_mine`
 *  row, with the act that takes it up. Nothing for a row that states nothing (`null`, no
 *  field, no row). A namespace a token inherits is taken up by the person who made the
 *  token, so that row offers no action. */
export function InYourSessions({
  entry,
  onTakeUp,
}: {
  entry: MyNamespaceEntry | undefined;
  onTakeUp: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!entry || entry.in_sessions == null) return null;
  if (entry.in_sessions) {
    return (
      <div className="mt-1 text-xs text-text-muted">
        <p>In your sessions: its guide and pinned memories at session start.</p>
        <p>With the Loom coding plugins: its file rules when you edit a matching file.</p>
      </div>
    );
  }
  if (entry.inherited) {
    return (
      <p className="mt-1 text-xs text-text-muted">
        Not in this token's sessions: the person who made the token takes it up.
      </p>
    );
  }
  const takeUp = () => {
    setBusy(true);
    setError(null);
    onTakeUp()
      .catch((e) => setError(humanizeError(e, { bare: true })))
      .finally(() => setBusy(false));
  };
  return (
    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-text-muted">
      <span>Not in your sessions.</span>
      <Button type="secondary" htmlType="button" loading={busy} onClick={takeUp}>
        Take it up
      </Button>
      {error && <span role="alert">Couldn't take it up: {error}</span>}
    </div>
  );
}
