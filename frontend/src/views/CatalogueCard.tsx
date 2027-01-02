import { useId, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import type { CatalogCard, CatalogItem } from "../api/catalog";
import { CardClocks, Word } from "../components/CardClocks";
import { CardFindings } from "../components/CardFindings";
import { ColumnValue } from "../components/ColumnValue";
import { ModeAdvicePanel } from "../components/ModeAdvicePanel";
import { Chip, MetaList, MetaRow, Panel, SectionHeading, TipTarget } from "../components/ui";
import {
  cardHeadline,
  CLOCK_WORDS,
  costLine,
  EDIT_CARD,
  HIT_AT_1_TITLE,
  hitAt1Line,
  ITEMS_SHOWN,
  MIRRORED_SPEND_NOTE,
  probeLines,
  summaryFor,
  wordItems,
} from "../lib/catalogCard";
import { fmtDuration } from "../lib/duration";
import { fmtInt } from "../lib/format";
import { rateWords } from "../lib/knowledgeSources";
import { cardRolling } from "../lib/modeAdvice";
import { ARCHIVED, ARCHIVED_ON_LABEL, archivedText } from "../lib/sourceArchive";
import { linkPatternLine } from "../lib/sourceContract";

export const DESCRIPTION_WITHHELD = "Description withheld: it fails the card lint (see findings).";
export const TAGS_PENDING = "Tags are being applied to copies.";
export const DOCUMENTS_WITHHELD = "Withheld: your labels may hide documents of this namespace, or could not be read.";

const STATE_TONE: Readonly<Record<string, BadgeState>> = {
  current: "success",
  behind: "warning",
  not_syncing: "danger",
  failed: "danger",
};

function ItemRow({ item }: { item: CatalogItem }) {
  const behind = item.content_state === "behind" ? CLOCK_WORDS.behind : null;
  return (
    <li className="py-1">
      <div className="flex flex-wrap items-center gap-x-2">
        <span className="font-medium">{item.name}</span>
        {/* An item an admin's access lists do not admit: its name and listing, no count. */}
        {item.visibility === "name_only" ? (
          <span className="text-text-muted">{item.listing_state || "name only"}</span>
        ) : (
          <>
            {item.documents !== null && (
              <span className="text-text-muted">{`${fmtInt(item.documents)} ${item.documents === 1 ? "document" : "documents"}`}</span>
            )}
            {item.listing_state === "stale" && <span className="text-text-muted">stale</span>}
            {behind && <Word worded={behind} />}
          </>
        )}
      </div>
      {item.description && <p className="text-text-muted">{item.description}</p>}
      {item.tags.length > 0 && (
        <div className="mt-0.5 flex flex-wrap gap-1">
          {item.tags.map((tag) => (
            <Chip key={tag} label={tag} outline mono target="none" />
          ))}
        </div>
      )}
    </li>
  );
}

/**
 * One catalogue card as the server answered it: its headline (name, kind and type, mode,
 * tier, state, authority grade), its description and tags, its clocks, capability words,
 * link pattern, archive and items, the summary lines that name it, its probe, how often its examples
 * find it first and its mode advice. The spend, rate and lint lines, and the advice's
 * figures, show only when the answer carries them, which is a namespace admin's; the card
 * computes none of them. A move the server marks `applicable` has Apply, and `onApplied`
 * runs once one is taken, with the focus on the card's name. `onEdit` (an admin's source
 * card) opens its Edit card dialog.
 */
export function CatalogueCard({
  card,
  summary,
  org,
  level = 3,
  onApplied,
  onEdit,
}: {
  card: CatalogCard;
  /** The read's summary lines; the card shows those that name it. */
  summary: readonly string[];
  org: string;
  level?: 3 | 4;
  onApplied: () => void;
  onEdit?: () => void;
}) {
  const id = useId();
  const [all, setAll] = useState(false);
  const head = cardHeadline(card);
  // The answer carries lint findings to a namespace admin alone.
  const admin = card.card_lint !== null;
  const findings = card.card_lint ?? [];
  const withheld =
    card.description === null && findings.some((f) => f.action === "refuse" && f.field === "description");
  const items = all ? card.items : card.items.slice(0, ITEMS_SHOWN);
  const probe = probeLines(card, admin);
  const hitAt1 = hitAt1Line(card.probe);
  const words = wordItems(card.capabilities);
  // The contract's link pattern, printed as the Contract section and the Library row do.
  const linkPattern = card.contract?.link_pattern;
  const rate = card.rate ? rateWords(card.rate) : null;
  // Every source card carries a lifecycle; only an archive date, set or reached, has a row.
  const lifecycle = card.lifecycle?.archived_on ? card.lifecycle : null;
  return (
    <Panel as="section" aria-labelledby={id} className="space-y-2 text-sm">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <SectionHeading label={card.name} level={level} id={id} focusable />
        <Badge text={head.state} state={STATE_TONE[card.state] ?? "neutral"} size="sm" />
      </div>
      <p className="flex flex-wrap gap-x-1 text-xs text-text-muted">
        <span>{head.kind}</span>
        <span aria-hidden="true">·</span>
        <span>{head.type}</span>
        {head.mode && (
          <>
            <span aria-hidden="true">·</span>
            <Word worded={head.mode} />
          </>
        )}
        {head.tier && (
          <>
            <span aria-hidden="true">·</span>
            <Word worded={head.tier} />
          </>
        )}
        {head.authority && (
          <>
            <span aria-hidden="true">·</span>
            <Word worded={head.authority} />
          </>
        )}
      </p>
      {card.description ? (
        <p>{card.description}</p>
      ) : (
        withheld && <p className="text-text-muted">{DESCRIPTION_WITHHELD}</p>
      )}
      {card.tags.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {card.tags.map((tag) => (
            <Chip key={tag} label={tag} outline mono target="none" />
          ))}
        </div>
      )}
      <MetaList>
        <MetaRow label="Documents">
          {card.counts_withheld ? DOCUMENTS_WITHHELD : card.documents === null ? "—" : fmtInt(card.documents)}
        </MetaRow>
        {card.facet_prefixes.length > 0 && (
          <MetaRow label="Filter with" mono>
            {card.facet_prefixes.join(", ")}
          </MetaRow>
        )}
        {card.clocks && (
          <MetaRow label="Clocks">
            <CardClocks clocks={card.clocks} />
          </MetaRow>
        )}
        {words.length > 0 && (
          <MetaRow label="Capabilities">
            {words.map((item) => (
              <div key={item.word}>
                <Word worded={item} />
              </div>
            ))}
          </MetaRow>
        )}
        {linkPattern && (
          <MetaRow label="Link pattern">
            <code className="font-mono">{linkPattern.pattern}</code> {linkPatternLine(linkPattern)}
          </MetaRow>
        )}
        {lifecycle && (
          <MetaRow label={lifecycle.status === "archived" ? ARCHIVED : ARCHIVED_ON_LABEL} tone="warn">
            {lifecycle.status === "archived"
              ? `${ARCHIVED_ON_LABEL} ${archivedText(lifecycle)}`
              : archivedText(lifecycle)}
          </MetaRow>
        )}
      </MetaList>
      {items.length > 0 && (
        <ul className="divide-y divide-border">
          {items.map((item) => (
            <ItemRow key={item.key} item={item} />
          ))}
        </ul>
      )}
      {!all && card.items.length > ITEMS_SHOWN && (
        <Button type="secondary" htmlType="button" onClick={() => setAll(true)}>
          {`Show all ${fmtInt(card.items.length)} items`}
        </Button>
      )}
      {summaryFor(card, summary).map((line) => (
        <p key={line} className="text-text-muted">
          {line}
        </p>
      ))}
      {card.pending_notice.map((p) => (
        <p key={p.item_key} className="text-text-muted">
          {p.age_s !== null
            ? `${p.name} waits for its notice (${fmtDuration(p.age_s * 1000)})`
            : `${p.name} waits for its notice`}
        </p>
      ))}
      {probe.length > 0 && (
        <ul aria-label="Probe" className="text-warn">
          {probe.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
      {hitAt1 && (
        <p className="text-text-muted">
          <TipTarget tip={HIT_AT_1_TITLE} underline>
            {hitAt1}
          </TipTarget>
        </p>
      )}
      {card.mode_advice && (
        <ModeAdvicePanel
          advice={card.mode_advice}
          rolling={cardRolling(card)}
          scope={{ org, namespace: card.namespace }}
          name={card.name}
          focusAfterId={id}
          onApplied={onApplied}
        />
      )}
      {card.tags_pending && <p className="text-text-muted">{TAGS_PENDING}</p>}
      {(card.cost_30d || rate || findings.length > 0) && (
        <fieldset aria-label="Admin details" className="min-w-0 space-y-1 border-t border-border pt-2">
          {card.cost_30d && (
            <p>
              {costLine(card.cost_30d)}
              {!card.cost_30d.includes_mirrors && <span className="text-text-muted">{` ${MIRRORED_SPEND_NOTE}`}</span>}
            </p>
          )}
          {rate && (
            <p>
              {"Rate: "}
              <ColumnValue value={rate} />
            </p>
          )}
          {findings.length > 0 && <CardFindings findings={findings} label="Lint findings" actions />}
        </fieldset>
      )}
      {onEdit && (
        <Button type="secondary" htmlType="button" onClick={onEdit}>
          {EDIT_CARD}
        </Button>
      )}
    </Panel>
  );
}
