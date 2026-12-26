import type { NamespaceInfo } from "../../api";
import type { Hold } from "./fields";
import { SettingRows } from "./SettingRows";
import type { SettingsSubject } from "./tabs";

/** How the place's answers are made: the Answers rows of `SETTING_FIELDS`, the namespaces an
 *  answer here reads when its question names none. */
export function AnswersTab({
  subject,
  info,
  admin,
  locked,
  reread,
  hold,
}: {
  subject: SettingsSubject;
  info: NamespaceInfo;
  admin: boolean;
  locked: boolean;
  reread: () => Promise<NamespaceInfo | null>;
  /** Each save runs under it: a namespace's dialog's lock. */
  hold?: Hold;
}) {
  return (
    <SettingRows
      tab="answers"
      subject={subject}
      info={info}
      admin={admin}
      locked={locked}
      reread={reread}
      hold={hold}
    />
  );
}
