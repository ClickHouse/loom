import type { ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { Withheld } from "../api/labels";
import {
  drawnFromLine,
  KEPT_TITLE,
  keptSaveNotice,
  publishTo,
  REQUEST_PUBLICATION,
  SAVE_LABELLED,
} from "../lib/labelWords";
import type { KeptSave } from "../lib/useOutcomeDryRun";
import { Alert } from "./ui/Alert";

/**
 * Before a write is sent: the write would be kept in its writer's own scope, since an item
 * it draws on is one some reader of its target may not read. Shown only for a `withheld`
 * that names where it is kept (`kept_in`); a labelled write whose outside readers could not
 * be counted carries `withheld` without it and shows nothing. Names the items only when
 * the server names them to the writer, and holds the actions the caller passes. `text`, the
 * caller's own words for the notice, stands in for the server's message and names the items
 * itself.
 */
export function KeptNotice({
  withheld,
  text,
  actions,
}: {
  withheld: Withheld | null | undefined;
  text?: string;
  actions?: ReactNode;
}) {
  if (!withheld?.kept_in) return null;
  const items = text === undefined ? drawnFromLine(withheld.items) : null;
  return (
    <div role="status" className="space-y-1.5">
      {/* The title in the text: Click UI renders an Alert's title as a heading, out of a
          dialog's heading order. */}
      <Alert
        state="warning"
        size="small"
        text={
          <>
            <span className="font-medium">{KEPT_TITLE}.</span> {text ?? withheld.message}
          </>
        }
      />
      {items && <p className="m-0 text-xs text-text-muted break-words">{items}</p>}
      {actions}
    </div>
  );
}

/**
 * Before a memory save whose dry run says it would be kept in the person's own scope
 * (`useOutcomeDryRun`): the notice, naming its target and the items only when the server
 * names them, and the ways to store it for more readers: Save for readers its items admit,
 * and Publish where the person could publish it to the target's readers, else Request
 * publication. Nothing while the answer keeps nothing.
 */
export function KeptSaveNotice({
  save,
  namespace,
  busy,
  onLabelled,
  onPublish,
  onRequest,
}: {
  save: KeptSave;
  namespace: string;
  busy: boolean;
  onLabelled: () => void;
  onPublish: () => void;
  onRequest: () => void;
}) {
  const withheld = save.outcome?.withheld;
  if (!withheld?.kept_in) return null;
  return (
    <KeptNotice
      withheld={withheld}
      text={keptSaveNotice(withheld, namespace)}
      actions={
        <div className="flex flex-wrap gap-2">
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onLabelled}>
            {SAVE_LABELLED}
          </Button>
          {save.canPublish === true && (
            <Button type="secondary" htmlType="button" disabled={busy} onClick={onPublish}>
              {publishTo(namespace)}
            </Button>
          )}
          {save.canPublish === false && (
            <Button type="secondary" htmlType="button" disabled={busy} onClick={onRequest}>
              {REQUEST_PUBLICATION}
            </Button>
          )}
        </div>
      }
    />
  );
}
