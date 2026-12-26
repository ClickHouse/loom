import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { updateKnowledgeSource, type KnowledgeSourceUnfurlChange } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui";
import { described, fieldError } from "../components/ui/fieldError";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { ApiError } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { useMounted } from "../lib/hooks";
import {
  nonBlankLines,
  SOURCE_FIELD_LABELS,
  UNFURL_APPLIES,
  UNFURL_LABEL,
  UNFURL_SAVED,
  type UnfurlLimitsView,
  type UnfurlStoredView,
} from "../lib/knowledgeSources";
import { NotAppliedError, requireApplied } from "../lib/notApplied";

type Limit = "per_item" | "timeout_s" | "max_chars";

const LIMITS: readonly { field: Limit; label: string; min: number }[] = [
  { field: "per_item", label: "Links quoted per item", min: 0 },
  { field: "timeout_s", label: "Seconds one item's fetches may take", min: 1 },
  { field: "max_chars", label: "Characters kept per quoted page", min: 1000 },
];

/** A limit field's text as sent: null for an empty field, which takes the deployment's
 *  limit; undefined for text that is no whole number. */
function typedLimit(text: string): number | null | undefined {
  const value = text.trim();
  if (!value) return null;
  return /^\d{1,7}$/.test(value) ? Number(value) : undefined;
}

const shownLimit = (value: number | null | undefined) => (value == null ? "" : String(value));

/** Where the server's refusal points in the form: a host or a key pattern by its place
 *  in its list, a limit by its field; null for a refusal of the whole option. */
function refusedAt(e: unknown): { field: string; message: string } | null {
  if (!(e instanceof ApiError)) return null;
  const field = typeof e.detail.field === "string" ? e.detail.field : "";
  return field.startsWith("unfurl.") ? { field: field.slice("unfurl.".length), message: humanizeError(e) } : null;
}

/**
 * A namespace admin's unfurl option of one source, prefilled from the option as stored:
 * the hosts whose pages the links in its items are quoted from, one per line, each limit
 * (an empty field takes this deployment's, shown as its placeholder and held as its
 * maximum) and the key patterns. Saving sends the whole option, so a limit left as it is
 * stays as stored; a save with no host turns unfurl off.
 */
export function UnfurlLinksDialog({
  org,
  namespace,
  name,
  stored,
  limits,
  layer = "dialog",
  onSaved,
  onClose,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The option as stored; null with none. */
  stored: UnfurlStoredView | null;
  /** This deployment's limits; null when no read answered them. */
  limits: UnfurlLimitsView | null;
  layer?: "dialog" | "confirm";
  onSaved: () => void;
  onClose: () => void;
}) {
  const id = useId();
  const mounted = useMounted();
  const [hosts, setHosts] = useState(() => (stored?.hosts ?? []).join("\n"));
  const [typed, setTyped] = useState<Record<Limit, string>>(() => ({
    per_item: shownLimit(stored?.per_item),
    timeout_s: shownLimit(stored?.timeout_s),
    max_chars: shownLimit(stored?.max_chars),
  }));
  const [patterns, setPatterns] = useState(() => (stored?.key_patterns ?? []).join("\n"));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refused, setRefused] = useState<{ field: string; message: string } | null>(null);
  const values = Object.fromEntries(LIMITS.map(({ field }) => [field, typedLimit(typed[field])])) as Record<
    Limit,
    number | null | undefined
  >;
  const invalid = LIMITS.some(({ field }) => values[field] === undefined);
  const listed = nonBlankLines(hosts);
  const hostError = refused?.field.startsWith("hosts") ? refused.message : null;
  const patternError = refused?.field.startsWith("key_patterns") ? refused.message : null;

  const save = async () => {
    if (busy || invalid) return;
    const option: KnowledgeSourceUnfurlChange = listed.length
      ? {
          hosts: listed,
          per_item: values.per_item ?? null,
          timeout_s: values.timeout_s ?? null,
          max_chars: values.max_chars ?? null,
          key_patterns: nonBlankLines(patterns),
        }
      : { hosts: [] };
    setBusy(true);
    setError(null);
    setRefused(null);
    try {
      const answer = await updateKnowledgeSource({ org, namespace }, name, { unfurl: option });
      requireApplied("knowledge.source.update", answer, ["unfurl"], { labels: SOURCE_FIELD_LABELS });
      if (!mounted.current) return;
      toast(UNFURL_SAVED, "ok");
      onSaved();
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      const at = e instanceof NotAppliedError ? null : refusedAt(e);
      if (at) setRefused(at);
      else setError(e instanceof NotAppliedError ? e.message : humanizeError(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      layer={layer}
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`${UNFURL_LABEL} · ${name}`}
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      >
        <div className="space-y-4">
          <p id={`${id}applies`} className="text-sm text-text-muted">
            {UNFURL_APPLIES}
          </p>
          <TextAreaField
            id={`${id}hosts`}
            label="Unfurl hosts, one per line"
            value={hosts}
            rows={3}
            readOnly={busy}
            {...described(`${id}hosts-hint`, fieldError(`${id}hosts-error`, hostError))}
            onChange={(value: string) => {
              setHosts(value);
              setRefused(null);
            }}
          />
          <p id={`${id}hosts-hint`} className="text-xs text-text-muted">
            Exact host names, such as docs.example.com, each on this deployment's outbound allowlist where it is
            enforced. No host turns unfurl off.
          </p>
          {LIMITS.map(({ field, label, min }) => {
            const most = limits?.[field];
            const problem =
              values[field] === undefined
                ? "Type a whole number, or leave it empty for this deployment's limit."
                : refused?.field === field
                  ? refused.message
                  : null;
            return (
              <NumberField
                key={field}
                id={`${id}${field}`}
                label={label}
                value={typed[field]}
                min={min}
                max={most}
                placeholder={most != null ? `${most} (this deployment's limit)` : undefined}
                disabled={busy}
                {...fieldError(`${id}${field}-error`, problem)}
                onChange={(value: string) => {
                  setTyped((t) => ({ ...t, [field]: value }));
                  setRefused(null);
                }}
              />
            );
          })}
          <TextAreaField
            id={`${id}patterns`}
            label="Key patterns, one per line"
            value={patterns}
            rows={3}
            readOnly={busy}
            {...described(`${id}patterns-hint`, fieldError(`${id}patterns-error`, patternError))}
            onChange={(value: string) => {
              setPatterns(value);
              setRefused(null);
            }}
          />
          <p id={`${id}patterns-hint`} className="text-xs text-text-muted">
            RE2 patterns: a link one matches may carry a key, and is never requested. A link with user information, a
            key-like query parameter or a fragment that is not a plain anchor is never requested either.
          </p>
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || invalid} loading={busy}>
            Save
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
