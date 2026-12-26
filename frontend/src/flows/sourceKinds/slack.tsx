/**
 * A slack source's fields: its channels, the channels it follows or proposes by name, its
 * window of earlier threads and a contact for its notice on the add form, and the follow
 * and propose switches Edit items shows the same way.
 */
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { MAX_BACKFILL_DAYS, slackChannelCap, WAITING_HEADING, type SourceForm } from "../../lib/knowledgeSources";
import { FollowPatterns, PROPOSE_LABELS, PROPOSE_PATTERNS_HELP } from "../FollowPatterns";
import type { KindFieldsProps } from "./index";

/** The Follow channels switch's label and what the form says under it. */
export const FOLLOW_CHANNELS_LABEL =
  "Follow channels: read every public channel the app is in, each after its notice is confirmed";
export const FOLLOW_NOTHING_READ = `Nothing is read until you confirm each channel's notice under ${WAITING_HEADING}.`;
/** The Propose channels by name switch's label and what the form says under it. */
export const PROPOSE_CHANNELS_LABEL = "Propose channels by name";
export const PROPOSE_NOTHING_READ =
  "Propose public channels whose names match; nothing is joined or read until you confirm each one and add the app.";

/** The switches and patterns `FollowSwitch` and `ProposeSwitch` take. */
interface PatternSwitchProps {
  idPrefix: string;
  on: boolean;
  include: string;
  exclude: string;
  onSwitch: (on: boolean) => void;
  onInclude: (text: string) => void;
  onExclude: (text: string) => void;
}

/** A slack form's Follow channels switch and its patterns, on the add form and in Edit
 *  items. */
export function FollowSwitch({ idPrefix, on, include, exclude, onSwitch, onInclude, onExclude }: PatternSwitchProps) {
  return (
    <>
      <div>
        <Switch
          label={FOLLOW_CHANNELS_LABEL}
          checked={on}
          onCheckedChange={(v) => onSwitch(v === true)}
          aria-describedby={`${idPrefix}-follow-note`}
        />
        <p id={`${idPrefix}-follow-note`} className="mt-1 text-xs text-text-muted">
          {FOLLOW_NOTHING_READ}
        </p>
      </div>
      {on && (
        <FollowPatterns
          idPrefix={idPrefix}
          include={include}
          exclude={exclude}
          onInclude={onInclude}
          onExclude={onExclude}
        />
      )}
    </>
  );
}

/** A slack form's Propose channels by name switch and its patterns, on the add form and
 *  in Edit items. */
export function ProposeSwitch({ idPrefix, on, include, exclude, onSwitch, onInclude, onExclude }: PatternSwitchProps) {
  return (
    <>
      <div>
        <Switch
          label={PROPOSE_CHANNELS_LABEL}
          checked={on}
          onCheckedChange={(v) => onSwitch(v === true)}
          aria-describedby={`${idPrefix}-propose-note`}
        />
        <p id={`${idPrefix}-propose-note`} className="mt-1 text-xs text-text-muted">
          {PROPOSE_NOTHING_READ}
        </p>
      </div>
      {on && (
        <FollowPatterns
          idPrefix={`${idPrefix}-propose`}
          include={include}
          exclude={exclude}
          onInclude={onInclude}
          onExclude={onExclude}
          labels={PROPOSE_LABELS}
          help={PROPOSE_PATTERNS_HELP}
        />
      )}
    </>
  );
}

/** What the channel cap is counted beside: the follow item, the propose item, or both. */
function besideItems(form: SourceForm): string {
  if (form.follow && form.propose) return " beside the follow and propose items";
  if (form.follow) return " beside the follow item";
  return form.propose ? " beside the propose item" : "";
}

/** A new slack source's channels, and the channels it follows or proposes by name. */
export function SlackItemsFields({ form, set }: KindFieldsProps) {
  return (
    <>
      <FollowSwitch
        idPrefix="ksrc"
        on={form.follow}
        include={form.followInclude}
        exclude={form.followExclude}
        onSwitch={(on) => set("follow", on)}
        onInclude={(v) => set("followInclude", v)}
        onExclude={(v) => set("followExclude", v)}
      />
      <ProposeSwitch
        idPrefix="ksrc"
        on={form.propose}
        include={form.proposeInclude}
        exclude={form.proposeExclude}
        onSwitch={(on) => set("propose", on)}
        onInclude={(v) => set("proposeInclude", v)}
        onExclude={(v) => set("proposeExclude", v)}
      />
      <div>
        <TextAreaField
          id="ksrc-channels"
          label={form.follow || form.propose ? "Channels (optional)" : "Channels"}
          rows={3}
          className="font-mono"
          value={form.channels}
          onChange={(v) => set("channels", v)}
          aria-describedby="ksrc-channels-help"
        />
        <p id="ksrc-channels-help" className="mt-1 text-xs text-text-muted">
          Links or ids, one per line; up to {slackChannelCap(form.follow, form.propose)}
          {besideItems(form)}. Link a channel, not a message.
        </p>
      </div>
    </>
  );
}

/** A new slack source's window of earlier threads, and a contact the notice carries,
 *  which stays in the form. */
export function SlackOptionsFields({ form, set }: KindFieldsProps) {
  return (
    <>
      <div>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span>Also read threads started in the last</span>
          <div className="w-24">
            <NumberField
              value={form.backfillDays}
              onChange={(v: string) => set("backfillDays", v)}
              min={0}
              max={MAX_BACKFILL_DAYS}
              aria-label="Days of earlier threads to read, 0 to 3,650"
              aria-describedby="ksrc-backfill-help"
            />
          </div>
          <span>days</span>
        </div>
        <p id="ksrc-backfill-help" className="mt-1 text-xs text-text-muted">
          Also used for channels added later and for Read again; you can change it. A thread started earlier is never
          read, even if people reply to it later.
        </p>
      </div>
      <div>
        <TextField
          label="Contact for removal requests (optional)"
          placeholder="privacy@example.com"
          autoComplete="off"
          value={form.contact}
          onChange={(v) => set("contact", v)}
          aria-describedby="ksrc-contact-help"
        />
        <p id="ksrc-contact-help" className="mt-1 text-xs text-text-muted">
          An email address or a channel. It is added to the notice; Loom does not store it.
        </p>
      </div>
    </>
  );
}
