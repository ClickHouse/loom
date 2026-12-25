/**
 * The read receipts of the namespaces the caller administers, newest first, a page at a
 * time. A hand-written iterator: `paginate` follows `next_cursor`, and `audit.reads` names
 * its next page as a whole call in `next`, whose window and filters its cursor is bound to.
 *
 *     for await (const receipt of auditReads(client, { org: "acme", bot: "desk" })) { ... }
 *
 * With no `namespace` the server reads every namespace the caller administers in the org;
 * with no `since` it reads the 24 hours before `until` (now when unset).
 */

import type { LoomClient } from "./client.js";
import type { AuditReadsInput, AuditReadsOutput, ReceiptRow } from "./generated/ops.js";

/** One page: `{rows, since, until, private_read, next}`. */
export async function auditReadsPage(client: LoomClient, input: AuditReadsInput): Promise<AuditReadsOutput> {
  return client.call("audit.reads", input);
}

/** Every receipt of the pages, following each page's `next` as the server named it until a
 *  page names none. */
export async function* auditReads(client: LoomClient, input: AuditReadsInput): AsyncGenerator<ReceiptRow, void, void> {
  let page = await auditReadsPage(client, input);
  for (;;) {
    yield* page.rows;
    if (!page.next) return;
    page = await auditReadsPage(client, page.next.arguments as unknown as AuditReadsInput);
  }
}
