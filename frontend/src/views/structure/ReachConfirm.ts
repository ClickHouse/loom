import type { Reach } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { docsCount, docsText } from "../../lib/docsText";

/**
 * The confirm an org-scope save opens once its dry run answered: how many namespaces the
 * change reaches, and the reach in the server's words (who keeps a copy, who hides it, which
 * spellings a namespace term keeps), one sentence a line. Answers whether to save.
 */
export function confirmReach(name: string, reach: Reach | null | undefined): Promise<boolean> {
  const lines = reach?.lines ?? [];
  return confirmAction({
    title: docsCount("ui.structure.reach_title", reach?.namespaces ?? 0, { name }),
    message: lines.length ? lines.join("\n") : docsText("ui.structure.reach_none"),
    confirmLabel: docsText("ui.structure.reach_save"),
  });
}
