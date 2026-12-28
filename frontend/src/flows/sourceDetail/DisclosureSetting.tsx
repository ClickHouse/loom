import { useState } from "react";
import { updateKnowledgeSource, type SourceDisclosure } from "../../api/knowledgeSources";
import { toast } from "../../components/Toast";
import { Alert, SectionHeading } from "../../components/ui";
import { ChoiceGroup } from "../../components/ui/ChoiceGroup";
import { humanizeError } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { SOURCE_FIELD_LABELS } from "../../lib/knowledgeSources";
import { requireApplied } from "../../lib/notApplied";

export const DISCLOSURE_OPTIONS = [
  {
    value: "declassify_role",
    label: "Holders of the declassify role",
    hint: "A person who holds the collection's declassify role and is on every item's list may publish a row drawn from its items, after a preview.",
  },
  { value: "off", label: "Nobody", hint: "No row drawn from its items is published past what their lists admit." },
] as const;

/**
 * A mirrored source's disclosure setting, shown to the place's administrator: who may
 * publish a memory drawn from its items to readers their lists do not admit. A change is
 * saved as soon as it is picked, alone, as the server takes it.
 */
export function DisclosureSetting({
  org,
  namespace,
  name,
  value,
}: {
  org: string;
  namespace: string;
  name: string;
  value: SourceDisclosure;
}) {
  const mounted = useMounted();
  const [held, setHeld] = useState<SourceDisclosure>(value);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const save = async (next: SourceDisclosure) => {
    if (busy || next === held) return;
    setBusy(true);
    setError(null);
    try {
      const out = await updateKnowledgeSource({ org, namespace }, name, { disclosure: next });
      requireApplied("knowledge.source.update", out, ["disclosure"], {
        governance: true,
        labels: SOURCE_FIELD_LABELS,
      });
      if (!mounted.current) return;
      setHeld(next);
      toast(next === "off" ? `Disclosure from ${name} turned off` : `Disclosure from ${name} allowed`, "ok");
    } catch (e) {
      if (mounted.current) setError(e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <section className="space-y-2">
      <SectionHeading label="Disclosure" level={4} />
      {error !== null && <Alert role="alert" state="danger" text={humanizeError(error)} />}
      <ChoiceGroup
        label="Who may publish rows drawn from its items"
        value={held}
        onChange={(v) => void save(v)}
        options={DISCLOSURE_OPTIONS}
        disabled={busy}
      />
    </section>
  );
}
