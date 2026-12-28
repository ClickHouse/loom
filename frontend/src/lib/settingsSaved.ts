// The bus that tells a view a namespace's or a collection's settings were written in this
// tab, so one that keeps them read (Ask AI's answer set) reads them again. A settings save
// (`saveFields`) calls it once the server answered the write.

type Listener = (org: string, namespace: string) => void;

const listeners = new Set<Listener>();

/** Tell every listener that the settings of `namespace` in `org` were written. */
export function settingsSaved(org: string, namespace: string): void {
  for (const listener of listeners) listener(org, namespace);
}

/** Call `listener` after each settings write in this tab; returns the unsubscribe. */
export function onSettingsSaved(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
