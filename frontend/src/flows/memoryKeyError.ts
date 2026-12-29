/** Both a short name and a path such as service/howto/retry are valid keys. */
export function memoryKeyError(value: string): string | null {
  return /\s/.test(value.trim()) ? "Use underscores or hyphens in place of spaces." : null;
}
