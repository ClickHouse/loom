import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import type { CollectionEntry } from "../api";
import { collectionTitle } from "../lib/collections";
import { oneOf } from "../lib/oneOf";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { TabTrigger } from "../components/ui/TabTrigger";
import { NOTHING_TO_SET, SETTINGS_TAB_TITLE, tabsShown, type SettingsTab } from "./namespaceSettings/tabs";

/**
 * A shared collection's settings, for its admin: the General, Answers, Governance and
 * Vector search tabs, each saying there is nothing to set yet. The dialog reads and sends
 * nothing; its budget, rules and regression suites keep their own entries in the
 * collection's menu.
 */
export function CollectionSettingsDialog({
  org,
  collection,
  open,
  onOpenChange,
}: {
  org: string;
  collection: CollectionEntry;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  // Opened from the menu, which offers it to the collection's admin alone. A collection's
  // name is its namespace's.
  const subject = { kind: "collection", org, collection: collection.namespace, address: collection.namespace } as const;
  const tabs = tabsShown(subject, true);
  const [tab, setTab] = useState<SettingsTab>("general");
  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      title={`Settings · ${collectionTitle(collection)}`}
      className="w-full max-w-[600px]"
    >
      <Tabs value={tab} onValueChange={(v) => setTab(oneOf(tabs, v) ?? "general")}>
        <Tabs.TriggersList className="mb-4" aria-label="Settings">
          {tabs.map((t) => (
            <TabTrigger key={t} value={t}>
              {SETTINGS_TAB_TITLE[t]}
            </TabTrigger>
          ))}
        </Tabs.TriggersList>
        {tabs.map((t) => (
          <Tabs.Content key={t} value={t}>
            <p className="m-0 text-sm text-text-muted">{NOTHING_TO_SET}</p>
          </Tabs.Content>
        ))}
      </Tabs>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onOpenChange(false)}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}
