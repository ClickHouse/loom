import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { readSourceCard, type CatalogCard, type SourceCardSummary } from "../../api/catalog";
import { CardClocks, Word } from "../../components/CardClocks";
import { UnreadLine } from "../../components/ReadFailure";
import { Chip, MetaList, MetaRow, SectionHeading } from "../../components/ui";
import { AUTHORITY_WORDS, EDIT_CARD, TIER_WORDS, wordsOf } from "../../lib/catalogCard";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";

export const CLOCKS_UNREAD = "Clocks could not be read.";
export const CARD_NOT_READ = "The card could not be read.";

// The card's parts the block shows: `mode` carries the tier.
const CLOCK_FIELDS = ["clocks", "mode"] as const;

type Clocks =
  | { kind: "loading" | "absent" }
  | { kind: "error"; error: unknown }
  | { kind: "ready"; card: CatalogCard | null };

/**
 * A source's card at the top of its Overview, for every reader of its place: the
 * description, tags and authority grade from the details' card, and the clocks and the
 * quality tier from one catalogue read of the source, made again with each read of the
 * details (`version`). These are the details' only clocks. A server without the card shows
 * none of its lines, and one without the catalogue no clock or tier; a failed read says
 * so, the clocks' with its request id. `onEdit` (the place's administrator) opens the Edit
 * card dialog over a card that was read.
 */
export function CardBlock({
  org,
  namespace,
  name,
  card,
  version,
  onEdit,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The details' card; undefined from a server without it, null when it could not be
   *  read. */
  card: Partial<SourceCardSummary> | null | undefined;
  /** Moves each time the details read the source again, after a change such as a new mode
   *  that moves the tier: the clocks and the tier are read again. */
  version: number;
  onEdit?: () => void;
}) {
  const id = useId();
  const [clocks, setClocks] = useState<Clocks>({ kind: "loading" });
  useAbortableEffect(
    async (signal, live) => {
      try {
        const read = await readSourceCard({ org, namespace }, name, CLOCK_FIELDS, { signal });
        if (live()) setClocks({ kind: "ready", card: read });
      } catch (e) {
        if (live()) setClocks(isOpAbsent(e) ? { kind: "absent" } : { kind: "error", error: e });
      }
    },
    [org, namespace, name, version],
  );
  const read = clocks.kind === "ready" ? clocks.card : null;
  const tier = read ? wordsOf(TIER_WORDS, read.quality_tier) : null;
  const authority = card ? wordsOf(AUTHORITY_WORDS, card.authority ?? "unrated") : null;
  const edit = onEdit && card != null;
  if (card === undefined && !read?.clocks && !tier && clocks.kind !== "error") return null;
  return (
    <section aria-labelledby={id} className="space-y-2">
      <SectionHeading label="Card" level={4} id={id} />
      {card === null && <p className="text-sm text-text-muted">{CARD_NOT_READ}</p>}
      {card?.description && <p className="text-sm">{card.description}</p>}
      {!!card?.tags?.length && (
        <div className="flex flex-wrap gap-1">
          {card.tags.map((tag) => (
            <Chip key={tag} label={tag} outline mono target="none" />
          ))}
        </div>
      )}
      {(authority || tier || read?.clocks) && (
        <MetaList>
          {authority && (
            <MetaRow label="Authority">
              <Word worded={authority} />
            </MetaRow>
          )}
          {tier && (
            <MetaRow label="Tier">
              <Word worded={tier} />
            </MetaRow>
          )}
          {read?.clocks && (
            <MetaRow label="Clocks">
              <CardClocks clocks={read.clocks} />
            </MetaRow>
          )}
        </MetaList>
      )}
      {clocks.kind === "error" && <UnreadLine line={CLOCKS_UNREAD} error={clocks.error} />}
      {edit && (
        <Button type="secondary" htmlType="button" onClick={onEdit}>
          {EDIT_CARD}
        </Button>
      )}
    </section>
  );
}
