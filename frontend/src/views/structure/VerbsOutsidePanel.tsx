import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ontologyVerbs, type OntologyVerb } from "../../api/structure";
import { SectionHeading } from "../../components/ui";
import { docsCount, docsText } from "../../lib/docsText";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";

/** How many verbs the panel lists, most memories first. */
const VERBS_SHOWN = 5;

/**
 * "Verbs in facts but not in the vocabulary": the verbs this namespace's facts store that no
 * relation of its vocabulary resolves, most memories first, each with Add term. Its own read,
 * so the vocabulary does not wait for it; read again with each read of the vocabulary
 * (`listed` changes), so a verb a new term covers leaves it, the verbs shown staying until
 * the answer comes. Nothing shows when no verb is outside the vocabulary, in a namespace
 * that holds no memories' facts, and from a server without the op.
 */
export function VerbsOutsidePanel({
  scope,
  listed,
  onAdd,
}: {
  scope: { org: string; namespace: string };
  /** The vocabulary as last read. */
  listed: unknown;
  /** Opens the term dialog for a relation of the stored verb. */
  onAdd: (stored: string) => void;
}) {
  const headingId = useId();
  const [answer, setAnswer] = useState<{ verbs: OntologyVerb[]; truncated: boolean } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [gone, setGone] = useState(false);
  const [retry, setRetry] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      if (gone) return;
      setError(null);
      void ontologyVerbs(scope, { limit: VERBS_SHOWN }, { signal })
        .then((a) => {
          if (live()) setAnswer(a);
        })
        .catch((e: unknown) => {
          if (!live()) return;
          if (isOpAbsent(e)) setGone(true);
          else setError(e);
        });
    },
    [scope.org, scope.namespace, listed, retry, gone],
  );
  if (gone || (answer && !error && answer.verbs.length === 0)) return null;
  return (
    <section aria-labelledby={headingId} className="mt-4">
      <SectionHeading id={headingId} label={docsText("ui.structure.verbs.heading")} level={3} />
      {error ? (
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <p className="m-0 text-xs text-danger">{docsText("ui.structure.verbs.failed")}</p>
          <Button type="secondary" htmlType="button" onClick={() => setRetry((n) => n + 1)}>
            {docsText("ui.structure.verbs.retry")}
          </Button>
        </div>
      ) : !answer ? (
        <p className="m-0 mt-1 text-xs text-text-muted">{docsText("ui.structure.verbs.loading")}</p>
      ) : (
        <>
          <ul className="m-0 mt-1 list-none space-y-1 p-0">
            {answer.verbs.map((v) => (
              <li key={v.stored} className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-xs">
                  {docsCount("ui.structure.verbs.row", v.facts, { stored: v.stored, memories: fmtInt(v.memories) })}
                </span>
                <Button
                  type="secondary"
                  htmlType="button"
                  aria-label={docsText("ui.structure.verbs.add_named", { stored: v.stored })}
                  onClick={() => onAdd(v.stored)}
                >
                  {docsText("ui.structure.add")}
                </Button>
              </li>
            ))}
          </ul>
          {answer.truncated && (
            <p className="m-0 mt-1 text-xs text-text-muted">{docsText("ui.structure.verbs.more")}</p>
          )}
        </>
      )}
    </section>
  );
}
