import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { NamespaceInfo, ProposalPolicy, TeamPromotion } from "../api/admin";
import { CopyButton } from "../components/CopyButton";
import { PUBLICATION_TOPICS, PROJECT_LESSONS, promotionHold, promotionSummary, validPromotion } from "../lib/teamRules";

export function TeamPromotionEditor({
  ns,
  policy,
  locked,
  save,
}: {
  ns: NamespaceInfo;
  policy: ProposalPolicy;
  locked: boolean;
  save: (rule: TeamPromotion | null) => Promise<void>;
}) {
  const id = useId();
  const current = policy.promotion;
  const [editing, setEditing] = useState(false);
  const [topic, setTopic] = useState("");
  const [prefix, setPrefix] = useState("");
  const [passes, setPasses] = useState("");
  const [people, setPeople] = useState("");
  const [confirmedPasses, setConfirmedPasses] = useState<number | null>(null);
  const startEditing = () => {
    setTopic(current?.topic ?? PROJECT_LESSONS.topic);
    setPrefix(current?.key_prefix ?? PROJECT_LESSONS.key_prefix);
    setPasses(String(current?.min_passes ?? Math.max(2, policy.min_passes)));
    setPeople(String(current?.min_contributors ?? 2));
    setConfirmedPasses(null);
    setEditing(true);
  };
  const rule = { key_prefix: prefix, topic, min_passes: Number(passes), min_contributors: Number(people) };
  const requiredPasses = Math.max(policy.min_passes, rule.min_passes);
  const consent = confirmedPasses === requiredPasses;
  const valid = validPromotion(rule);
  const hold = promotionHold(ns);
  const modeOff = !ns.curator_mode || ns.curator_mode === "off";
  const choose = PUBLICATION_TOPICS.find((x) => x.topic === topic && prefix === x.key_prefix);
  const update = (change: () => void) => {
    setConfirmedPasses(null);
    change();
  };
  const blocked = locked || !!hold || modeOff;
  return (
    <section aria-label="Team publication" className="space-y-3 rounded-lg border border-border p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="m-0 text-sm font-semibold">Automatic publication</h3>
        <span className="text-xs text-text-muted">{current ? (hold || modeOff ? "Paused" : "On") : "Off"}</span>
      </div>
      {current ? (
        <p className="text-sm break-words">
          For <code>{current.key_prefix}</code> with <code>{current.topic}</code>.{" "}
          {promotionSummary(current, policy.min_passes)}
        </p>
      ) : (
        <p className="text-sm">
          An admin reviews each proposal. Choose Project lessons to publish qualifying contributions from members who
          enabled automatic sharing.
        </p>
      )}
      {hold || modeOff ? (
        <p className="text-xs text-text-muted">
          {hold ?? "Choose Findings only or Assist in the Curator settings to use this rule."}
        </p>
      ) : null}
      {!editing && (
        <div className="flex flex-wrap gap-2">
          <Button htmlType="button" type="secondary" disabled={blocked} onClick={startEditing}>
            {current ? "Edit rule" : "Set up publication"}
          </Button>
          {current && (
            <Button htmlType="button" type="secondary" disabled={locked} onClick={() => void save(null)}>
              Turn off publication
            </Button>
          )}
        </div>
      )}
      {editing && (
        <>
          <Select
            label="Start with"
            value={choose?.topic ?? "custom"}
            options={[
              ...PUBLICATION_TOPICS.map((x) => ({ label: x.label, value: x.topic })),
              { label: "Custom topic", value: "custom" },
            ]}
            onSelect={(value) =>
              update(() => {
                const preset = PUBLICATION_TOPICS.find((x) => x.topic === value);
                setTopic(preset?.topic ?? "");
                setPrefix(preset?.key_prefix ?? "");
                if (preset === PROJECT_LESSONS && Number(people) < 2) setPeople("2");
              })
            }
          />
          <div className="grid gap-3 sm:grid-cols-2">
            <TextField
              id={id + "prefix"}
              label="Key starts with"
              placeholder="runbooks/"
              value={prefix}
              onChange={(v) => update(() => setPrefix(v))}
            />
            <TextField
              id={id + "tag"}
              label="Required topic tag"
              placeholder="runbook"
              value={topic}
              onChange={(v) => update(() => setTopic(v))}
            />
            <NumberField
              id={id + "passes"}
              label="Passing grades (2–1,000)"
              min={2}
              max={1000}
              step={1}
              value={passes}
              onChange={(v) => update(() => setPasses(v))}
            />
            <NumberField
              id={id + "people"}
              label="Different contributors (1–6)"
              min={1}
              max={6}
              step={1}
              value={people}
              onChange={(v) => update(() => setPeople(v))}
            />
          </div>
          <div className="space-y-2 text-sm break-words" aria-live="polite">
            {valid ? (
              <>
                <strong>What this rule would do</strong>
                <dl className="m-0 grid gap-x-3 gap-y-1.5 sm:grid-cols-[max-content_minmax(0,1fr)]">
                  <dt className="font-medium">Personal</dt>
                  <dd className="m-0 text-text-muted">Preferences and untagged notes stay at the source.</dd>
                  <dt className="font-medium">Team review</dt>
                  <dd className="m-0 text-text-muted">
                    {choose === PROJECT_LESSONS ? (
                      <>
                        Members enable automatic sharing in Memories → Copy rules. Their agents use each member’s own
                        key prefix and the tags for <code>{ns.namespace}</code> from that rule.
                      </>
                    ) : (
                      <>
                        Members can share <code>{prefix}example</code> with <code>share-with-team</code> and{" "}
                        <code>{topic}</code>.
                      </>
                    )}
                  </dd>
                  <dt className="font-medium">Automatic</dt>
                  <dd className="m-0 text-text-muted">
                    With <code>auto-publish</code> on both the lesson and the member’s rule,{" "}
                    {promotionSummary(rule, policy.min_passes).toLowerCase()}
                  </dd>
                </dl>
                <p className="text-xs text-text-muted">
                  Conflicts, harm reports and failed checks keep copies in review.
                </p>
              </>
            ) : (
              <p>
                Use a key path ending in / and a separate topic tag. Use letters, digits, dots, hyphens or underscores.
                Check both number ranges.
              </p>
            )}
          </div>
          <Checkbox
            checked={consent}
            disabled={blocked || !valid}
            onCheckedChange={(v) => setConfirmedPasses(v === true ? requiredPasses : null)}
            label="I trust this team’s grading process. Publish matching copies without human verification."
          />
          <div className="flex flex-wrap gap-2">
            <Button
              htmlType="button"
              type="primary"
              disabled={!valid || !consent || blocked}
              onClick={() => void save(rule)}
            >
              Save publication rule
            </Button>
            <Button htmlType="button" type="secondary" onClick={() => update(() => setEditing(false))}>
              Cancel edit
            </Button>
            {valid && (
              <CopyButton
                className="shrink-0"
                label="Copy policy JSON"
                text={JSON.stringify({ ...policy, promotion: rule }, null, 2)}
              />
            )}
          </div>
        </>
      )}
    </section>
  );
}
