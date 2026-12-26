/** The most bytes of a document a plan or an apply reads (`ontology_doc.MAX_BYTES`): a file
 *  past it applies in parts. */
export const PLAN_MAX_BYTES = 2 * 1024 * 1024;

/** `bytes` in MiB to a tenth, rounded up, so a size just past the bound never reads as the
 *  bound. */
export function mibUp(bytes: number): string {
  return (Math.ceil((bytes * 10) / (1024 * 1024)) / 10).toFixed(1);
}
