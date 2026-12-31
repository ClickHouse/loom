import { Button } from "@clickhouse/click-ui/Button";
import { useStore } from "../lib/state";
import { useId } from "react";

/** Why a place the Library shows has no document sources of its own, by what it is. */
export const NO_SOURCES = {
  all: "Open a collection or namespace to see its sources. All documents combines multiple places.",
  personal: "My files holds personal uploads. Choose a shared collection to connect a source.",
  repository: "A repository's documents come from its own files: it has no document sources.",
} as const;

/** A source link can point at a place without its own connections. */
export function NoSourcesPanel({ line }: { line: string }) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId} className="mb-6">
      <h2 id={headingId} className="mb-2 text-sm font-semibold text-text">
        Sources
      </h2>
      <p className="m-0 text-sm text-text-muted">{line}</p>
      <Button
        type="secondary"
        htmlType="button"
        onClick={() => useStore.getState().navigate("knowledge", { changes: { sources: null, sources_tab: null } })}
      >
        Close sources
      </Button>
    </section>
  );
}
