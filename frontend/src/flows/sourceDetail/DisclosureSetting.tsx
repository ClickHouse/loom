import { useEffect, useState } from "react";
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
 * saved as soon as it is picked, alone, as the server takes it. A setting the server could
 * not read, or whose stored choice it does not write, shows no choice, which the choices'
 * description says: either pick is sent, and the server refuses it until it reads the
 * stored choice, so the description promises no save. A choice saved here shows until a
 * later read of the details reads the setting, and `onSaved` hands it to the details, which
 * hold it over a read that started before the save: that read answers the choice stored
 * before it.
 */
export function DisclosureSetting({
  org,
  namespace,
  name,
  value,
  unread,
  readNumber,
  onSaved,
}: {
  org: string;
  namespace: string;
  name: string;
  value: SourceDisclosure;
  /** The server could not read the stored choice, or it is one this build does not write:
   *  `value` is the `off` it answers then, which says nothing of what is stored. */
  unread: boolean;
  /** The number of the read of the details that answered `value` and `unread`. */
  readNumber: number;
  /** The server stored a choice: the choice, reported whether or not the setting is still
   *  on the page. */
  onSaved: (choice: SourceDisclosure) => void;
}) {
  const mounted = useMounted();
  // The choice saved here; until one is, the choice the server read, or none.
  const [saved, setSaved] = useState<SourceDisclosure | null>(null);
  // A later read that read the setting replaces the choice saved here, which another
  // administrator may have changed since; a read that could not read it keeps the choice.
  useEffect(() => {
    if (!unread) setSaved(null);
  }, [readNumber, unread]);
  const held: SourceDisclosure | "" = saved ?? (unread ? "" : value);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const save = async (next: SourceDisclosure | "") => {
    if (busy || next === "" || next === held) return;
    setBusy(true);
    setError(null);
    try {
      const out = await updateKnowledgeSource({ org, namespace }, name, { disclosure: next });
      requireApplied("knowledge.source.update", out, ["disclosure"], {
        governance: true,
        labels: SOURCE_FIELD_LABELS,
      });
      onSaved(next);
      if (!mounted.current) return;
      setSaved(next);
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
      <ChoiceGroup<SourceDisclosure | "">
        label="Who may publish rows drawn from its items"
        value={held}
        onChange={(v) => void save(v)}
        options={DISCLOSURE_OPTIONS}
        disabled={busy}
        // Why no choice is selected, which a reader who moves to the choices hears.
        description={
          held === ""
            ? "Loom couldn't read this source's disclosure setting, or it holds a choice this server does not offer. Open the source again in a minute, or after the upgrade. Until Loom can read it, a choice picked here is not saved."
            : undefined
        }
      />
    </section>
  );
}
