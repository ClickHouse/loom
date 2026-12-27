import type { Reach } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { docsCount, docsText } from "../../lib/docsText";

/** The reach in the server's words, one sentence a line. */
const reachMessage = (reach: Reach | null | undefined) =>
  reach?.lines.length ? reach.lines.join("\n") : docsText("ui.structure.reach_none");

/**
 * The confirm an org-scope save opens once its dry run answered: how many namespaces the
 * change reaches, and the reach in the server's words (who keeps a copy, who hides it, which
 * spellings a namespace term keeps), one sentence a line. Answers whether to save.
 */
export function confirmReach(name: string, reach: Reach | null | undefined): Promise<boolean> {
  return confirmAction({
    title: docsCount("ui.structure.reach_title", reach?.namespaces ?? 0, { name }),
    message: reachMessage(reach),
    confirmLabel: docsText("ui.structure.reach_save"),
  });
}

/** The confirm of an org-scope Accept of `n` pending terms from `starter`, from the reach of
 *  the org plan of that apply. Answers whether to apply. */
export function confirmBulkReach(starter: string, n: number, reach: Reach | null | undefined): Promise<boolean> {
  const reached = docsCount("ui.structure.reach_namespaces", reach?.namespaces ?? 0);
  return confirmAction({
    title: docsCount("ui.structure.bulk.reach_title", n, { starter, reached }),
    message: reachMessage(reach),
    confirmLabel: docsCount("ui.structure.bulk.accept", n, { starter }),
  });
}
