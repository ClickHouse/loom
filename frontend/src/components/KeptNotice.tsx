import type { ReactNode } from "react";
import type { Withheld } from "../api/labels";
import { KEPT_TITLE, keptItems } from "../lib/labelWords";
import { Alert } from "./ui/Alert";

/**
 * Before a write is sent: the write would be kept in its writer's own scope, since an item
 * it draws on is one some reader of its target may not read. Shown only for a `withheld`
 * that names where it is kept (`kept_in`); a labelled write whose outside readers could not
 * be counted carries `withheld` without it and shows nothing. Names the items only when
 * the server names them to the writer, and holds the actions the caller passes.
 */
export function KeptNotice({ withheld, actions }: { withheld: Withheld | null | undefined; actions?: ReactNode }) {
  if (!withheld?.kept_in) return null;
  const items = keptItems(withheld.items);
  return (
    <div role="status" className="space-y-1.5">
      {/* The title in the text: Click UI renders an Alert's title as a heading, out of a
          dialog's heading order. */}
      <Alert
        state="warning"
        size="small"
        text={
          <>
            <span className="font-medium">{KEPT_TITLE}.</span> {withheld.message}
          </>
        }
      />
      {items && <p className="m-0 text-xs text-text-muted break-words">{items}</p>}
      {actions}
    </div>
  );
}
