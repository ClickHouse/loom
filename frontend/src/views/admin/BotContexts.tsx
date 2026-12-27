/**
 * Users → Bots → Keeps contexts apart: a platform admin's flag that attributes a bot's writes
 * to the per-item reads made for their own delegating person and audience alone, so more
 * readers read them. A bot's flags change only by saving the bot again
 * (`/v1/admin/bots.create` with `replace`), which ends its tokens: the confirm says what the
 * flag costs and that, before anything is sent. The listing never holds a bot's public key,
 * so a bot that proves itself with one is saved with the key the admin pastes.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { saveBotIsolatesContexts, type AdminBotRow } from "../../api";
import { humanizeError } from "../../lib/errorWords";
import {
  BOT_SAVE_ENDS_TOKENS,
  BOT_SAVE_JOURNALLED,
  KEEPS_CONTEXTS_APART,
  KEEPS_CONTEXTS_APART_COST,
} from "../../lib/labelWords";
import { toast } from "../../components/Toast";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { withCode } from "../../components/ui/withCode";

/** Why the switch is off limits for a bot carrying a flag this release cannot save again. */
export const UNKNOWN_FLAGS_LINE =
  "This bot carries a flag this release does not know: change it with `loom bot create --replace`.";

/** The switch, and the confirm a change of it opens. */
export function KeepsContextsApart({ bot, onChanged }: { bot: AdminBotRow; onChanged: () => void }) {
  const on = bot.flags?.isolates_contexts === true;
  const [asked, setAsked] = useState<boolean | null>(null);
  const blocked = (bot.flags?.unknown.length ?? 0) > 0;
  const help = `bot-contexts-help-${bot.org}-${bot.name}`;
  return (
    <div>
      <Switch
        label={KEEPS_CONTEXTS_APART}
        checked={on}
        disabled={blocked}
        onCheckedChange={(next) => setAsked(next === true)}
        aria-describedby={help}
        orientation="horizontal"
        dir="start"
      />
      <p id={help} className="mt-1 mb-0 text-xs text-text-muted">
        {blocked ? withCode(UNKNOWN_FLAGS_LINE) : KEEPS_CONTEXTS_APART_COST}
      </p>
      {asked !== null && <ContextsConfirm bot={bot} on={asked} onClose={() => setAsked(null)} onChanged={onChanged} />}
    </div>
  );
}

function ContextsConfirm({
  bot,
  on,
  onClose,
  onChanged,
}: {
  bot: AdminBotRow;
  on: boolean;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const needsKey = bot.key;
  const save = async () => {
    if (busy || (needsKey && !key.trim())) return;
    setBusy(true);
    setError(null);
    try {
      await saveBotIsolatesContexts(bot, on, needsKey ? key.trim() : "");
      toast(`${bot.name} ${on ? "keeps contexts apart" : "no longer keeps contexts apart"}`, "ok");
      onChanged();
      onClose();
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={on ? `Keep contexts apart for ${bot.name}?` : `Stop keeping contexts apart for ${bot.name}?`}
      className="w-full max-w-[560px]"
    >
      <div className="space-y-3 text-sm">
        <p className="m-0">{KEEPS_CONTEXTS_APART_COST}</p>
        <p className="m-0">{BOT_SAVE_ENDS_TOKENS}</p>
        <p className="m-0 text-text-muted">{BOT_SAVE_JOURNALLED}</p>
        {needsKey && (
          <TextAreaField
            id={`bot-contexts-key-${bot.org}-${bot.name}`}
            label="The bot's public key (PEM), as it is registered"
            value={key}
            onChange={setKey}
            rows={4}
          />
        )}
        {error !== null && <Alert role="alert" state="danger" text={humanizeError(error)} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          disabled={needsKey && !key.trim()}
          onClick={() => void save()}
        >
          Save
        </BusyButton>
      </ModalFooter>
    </Modal>
  );
}
