import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
  type KnowledgeSourceParsedLink,
} from "../api/knowledgeSources";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useMounted } from "../lib/hooks";
import {
  actorScope,
  detailsHidden,
  hasMiningSwitch,
  MINE_DECISIONS_HELP,
  MINE_DECISIONS_LABEL,
  sourceItemText,
  sourceLinkProblems,
  sourceLinks,
  type KnowledgeSource,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";
import { SourceLinkPreview, validateSourceLinkPreview } from "./SourceLinkPreview";

interface Props {
  org: string;
  namespace: string;
  source: KnowledgeSource;
  canManage: boolean;
  onClose: () => void;
  onUpdated: () => void;
  onCloseAutoFocus?: (event: Event) => void;
}

/** A definite refusal: the server answered that it wrote nothing. A lost answer, a timeout,
 *  a conflict or a server error leaves the outcome unknown. */
function refused(e: unknown): boolean {
  return e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 409;
}

export function EditSourceItemsDialog(props: Props) {
  const scope = useStore(actorScope);
  return (
    <EditSourceItems
      key={JSON.stringify([scope, props.org, props.namespace, props.source, props.canManage])}
      {...props}
    />
  );
}

function EditSourceItems({ org, namespace, source, canManage, onClose, onUpdated, onCloseAutoFocus }: Props) {
  const mounted = useMounted();
  const whoami = useStore((s) => s.whoami);
  // An ended session keeps the dialog and its input; changes wait for sign-in.
  const expired = useStore((s) => s.sessionExpired);
  const actor = actorScope(useStore.getState());
  const current = () => mounted.current && actor === actorScope(useStore.getState());
  const permitted =
    canManage &&
    (source.credential_mode !== "connected" ||
      (whoami?.org === org && !!whoami?.subject && source.owned_by_caller === true && !detailsHidden(source)));
  const allowed = permitted && !expired;
  const running = useRef(false);
  const linksField = useRef<HTMLDivElement>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const [linksText, setLinksText] = useState("");
  const [items, setItems] = useState(source.items ?? []);
  const [removed, setRemoved] = useState<number[]>([]);
  // The switch as the server holds it, and as the form has it; null: the source has none.
  const [storedMining, setStoredMining] = useState(hasMiningSwitch(source) ? source.mine_decisions === true : null);
  const [mining, setMining] = useState(storedMining);
  const miningChanged = mining !== storedMining;
  const [review, setReview] = useState<{ stamp: string; links: KnowledgeSourceParsedLink[]; valid: boolean } | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<"preview" | "save" | "reload" | null>(null);
  const [needsReload, setNeedsReload] = useState(false);
  const links = sourceLinks(linksText);
  const stamp = JSON.stringify([links, removed, mining]);
  const reviewed = !needsReload && review?.stamp === stamp && review.valid;
  const selected = items.filter((_, index) => removed.includes(index));
  const changed = links.length > 0 || selected.length > 0 || miningChanged;
  // The server decides the source's total, counting a link to an item it holds once; its
  // refusal of a total over the cap keeps the review.
  const problems = sourceLinkProblems(source.kind, links);
  // The server refuses removing every item: a source with none is retired instead.
  if (items.length > 0 && selected.length === items.length && links.length === 0)
    problems.push("A source keeps at least one item: retire the source to remove them all.");

  const run = async (save: boolean) => {
    if (!current() || !allowed || needsReload || running.current || !changed || problems.length || (save && !reviewed))
      return;
    running.current = true;
    setBusy(save ? "save" : "preview");
    setError(null);
    try {
      if (!save) {
        const controller = new AbortController();
        request.current = controller;
        const parsed = links.length
          ? (await parseKnowledgeSourceLinks({ org, namespace }, links, { signal: controller.signal })).links
          : [];
        if (!current()) return;
        const { matches, problems: failures } = validateSourceLinkPreview(parsed, source.kind, links);
        setReview(matches ? { stamp, links: parsed, valid: failures.length === 0 } : null);
        if (failures.length) {
          setError(failures.join(" "));
        }
      } else {
        await updateKnowledgeSource({ org, namespace }, source.name, {
          ...(links.length ? { add_links: links } : {}),
          ...(selected.length ? { remove_items: selected } : {}),
          ...(miningChanged && mining !== null ? { mine_decisions: mining } : {}),
        });
        if (!current()) return;
        onUpdated();
        onClose();
      }
    } catch (e) {
      if (!current()) return;
      if (save && refused(e)) {
        // A refusal wrote nothing: the review stands and the error says what to change.
        setError(humanizeError(e));
      } else {
        setReview(null);
        if (save) setNeedsReload(true);
        setError(humanizeError(e));
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(null);
    }
  };

  const reloadItems = async () => {
    if (!current() || running.current) return;
    running.current = true;
    setBusy("reload");
    setError(null);
    const controller = new AbortController();
    request.current = controller;
    try {
      const result = await listKnowledgeSources({ org, namespace }, { signal: controller.signal });
      if (!current()) return;
      const fresh = result.sources.find((entry) => entry.name === source.name);
      if (
        !fresh ||
        fresh.kind !== source.kind ||
        fresh.credential_mode !== source.credential_mode ||
        (fresh.credential_mode === "connected" && (fresh.owned_by_caller !== true || detailsHidden(fresh)))
      ) {
        setError("This source is no longer available to edit. Close this dialog and refresh sources.");
        return;
      }
      setItems(fresh.items ?? []);
      setRemoved([]);
      const freshMining = hasMiningSwitch(fresh) ? fresh.mine_decisions === true : null;
      setStoredMining(freshMining);
      setMining(freshMining);
      setReview(null);
      setNeedsReload(false);
      // The reload button goes with its note; focus moves to the field that comes next.
      requestAnimationFrame(() => linksField.current?.querySelector("textarea")?.focus());
    } catch (e) {
      if (current()) setError(humanizeError(e, { read: true }));
    } finally {
      running.current = false;
      if (mounted.current) setBusy(null);
    }
  };

  return (
    <DialogFrame
      open
      onCloseAutoFocus={onCloseAutoFocus}
      onOpenChange={(open) => {
        if (!open && busy !== "save") onClose();
      }}
      title={`Edit items · ${source.name}`}
      description={
        mining === null
          ? "Add content links or remove selected items from this source."
          : "Add content links, remove selected items, or turn decision mining on or off for this source."
      }
      footer={
        <>
          <CancelButton disabled={busy === "save"} />
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "preview"}
            disabled={busy !== null || needsReload || !allowed || !changed || problems.length > 0}
            onClick={() => void run(false)}
          >
            Review changes
          </Button>
          <Button
            type="primary"
            htmlType="button"
            loading={busy === "save"}
            disabled={busy !== null || !allowed || !reviewed || problems.length > 0}
            onClick={() => void run(true)}
          >
            Save changes
          </Button>
        </>
      }
    >
      <p className="text-xs text-text-muted">
        These changes apply to the source's current items without replacing its other selections, account or access
        mode. Removing an item stops future imports from it. Documents held by another item or source remain.
      </p>
      {expired ? (
        <ErrorNote>Your session ended: sign in again to review or save these changes. They stay here.</ErrorNote>
      ) : (
        !permitted && (
          <ErrorNote>You no longer have access to edit this source. Close it and refresh sources.</ErrorNote>
        )
      )}
      {needsReload && (
        <>
          <ErrorNote>
            Save could not be confirmed. Reload current items before trying again, then select removals and review any
            links you still want to add.
          </ErrorNote>
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "reload"}
            disabled={busy !== null || !allowed}
            onClick={() => void reloadItems()}
          >
            Reload current items
          </Button>
        </>
      )}
      <fieldset disabled={busy !== null || !allowed || needsReload} className="space-y-4" aria-label="Item changes">
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">Select items to remove</legend>
          {items.length ? (
            items.map((item, index) => (
              <Checkbox
                key={JSON.stringify(item)}
                label={sourceItemText(item)}
                checked={removed.includes(index)}
                onCheckedChange={() =>
                  setRemoved((values) =>
                    values.includes(index) ? values.filter((value) => value !== index) : [...values, index],
                  )
                }
              />
            ))
          ) : (
            <p className="text-xs text-text-muted">Current items are not available. You can still add links.</p>
          )}
        </fieldset>
        <div ref={linksField}>
          <TextAreaField
            id="source-added-links"
            label="Content links to add (one per line)"
            rows={4}
            value={linksText}
            onChange={setLinksText}
            autoFocus
          />
        </div>
        {mining !== null && (
          <div>
            <Switch
              label={MINE_DECISIONS_LABEL}
              checked={mining}
              onCheckedChange={(on) => setMining(on === true)}
              aria-describedby="source-mining-help"
            />
            <p id="source-mining-help" className="mt-1 text-xs text-text-muted">
              {MINE_DECISIONS_HELP}
            </p>
          </div>
        )}
      </fieldset>
      {problems.length > 0 && <ErrorNote>{problems.join(" ")}</ErrorNote>}
      {review?.stamp === stamp && (
        <>
          {review.links.length > 0 && <SourceLinkPreview links={review.links} expectedKind={source.kind} />}
          {reviewed && (
            <p role="status" className="text-sm">
              {[
                links.length > 0 && `${links.length} ${links.length === 1 ? "link" : "links"} to add`,
                selected.length > 0 && `${selected.length} ${selected.length === 1 ? "item" : "items"} to remove`,
                miningChanged && `decision mining turned ${mining ? "on" : "off"}`,
              ]
                .filter(Boolean)
                .join(" · ")}
              .{links.length > 0 && " Link format reviewed."} These changes have not been saved.
            </p>
          )}
        </>
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
