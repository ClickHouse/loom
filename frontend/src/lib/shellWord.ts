/** `value` as one shell word: quoted unless it holds only characters no shell reads. */
export function shellWord(value: string): string {
  return /^[\w.@:+-]+$/.test(value) ? value : `'${value.replaceAll("'", `'\\''`)}'`;
}
