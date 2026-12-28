import { useRef } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { OntologyEntry } from "../../api/structure";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal } from "../../components/ui/Modal";
import { docsCount, docsText } from "../../lib/docsText";
import { andList } from "../../lib/format";

/** The live entity types naming `name` as their parent type. */
export const liveChildren = (entries: readonly OntologyEntry[], name: string) =>
  entries
    .filter((e) => e.kind === "entity_type" && e.parent_type === name && e.status !== "tombstoned")
    .map((e) => e.name)
    .sort();

/**
 * The retire of an entity type that is the parent type of live types, asked before
 * anything is sent: retire it with every subtype below it (`below`, the subtypes' subtypes
 * included), or make its subtypes top-level and then retire it. Each is one apply. Cancel
 * holds the focus first; Escape cancels and the focus goes back to the opener (`Modal`).
 * While an org-scope action's dry run runs (`checking`), its status line says "Checking
 * reach…": the page's own line sits under the dialog, which hides it from a screen reader.
 * The two actions stay focusable while one runs (`BusyButton`), so the focus stays on the
 * one pressed, and a Cancel of its reach confirm gives it back there.
 */
export function SubtypesDialog({
  name,
  children,
  below,
  busy,
  checking,
  onRetireAll,
  onDetach,
  onCancel,
}: {
  name: string;
  /** The live types naming it as their parent type. */
  children: readonly string[];
  /** Every live type below it. */
  below: number;
  busy: boolean;
  checking: boolean;
  onRetireAll: () => void;
  onDetach: () => void;
  onCancel: () => void;
}) {
  const cancel = useRef<HTMLButtonElement>(null);
  return (
    <Modal
      open
      layer="confirm"
      onOpenAutoFocus={(e) => {
        e.preventDefault();
        cancel.current?.focus();
      }}
      onOpenChange={(v) => !v && onCancel()}
      title={docsText("ui.structure.subtypes.title", { name })}
      description={docsText("ui.structure.subtypes.body", { name, children: andList(children) })}
      className="w-full max-w-[520px]"
    >
      <p role="status" className="m-0 mt-2 text-sm text-text-muted">
        {checking && docsText("ui.structure.reach_checking")}
      </p>
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        <Button ref={cancel} type="secondary" htmlType="button" onClick={onCancel}>
          {docsText("ui.dialog.cancel")}
        </Button>
        <BusyButton type="secondary" htmlType="button" busy={busy} onClick={onDetach}>
          {docsCount("ui.structure.subtypes.detach", children.length)}
        </BusyButton>
        <BusyButton type="danger" htmlType="button" busy={busy} onClick={onRetireAll}>
          {docsCount("ui.structure.subtypes.with", below, { name })}
        </BusyButton>
      </div>
    </Modal>
  );
}
