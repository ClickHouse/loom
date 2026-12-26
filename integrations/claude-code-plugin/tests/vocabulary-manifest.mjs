// A version-1 team vocabulary manifest as a startup pack returns it, for the tests of
// lib/vocabulary.mjs and of the hooks that deliver it.
import { LABEL, LEAD } from "../lib/vocabulary.mjs";

export const REPO = "0a1b2c3d4e";
export const CUSTOMER = "customer — A paying account. Code: acme/billing:models/customer.py#Customer";
export const ORDER = "order — One line of a sales order. Code: acme/billing:models/order.py#Order";

/** Three terms: `customer` (alias `patron`) and `order` with refs,
 *  `sales_order` without. */
export const MANIFEST = {
  version: 1,
  label: LABEL,
  lead: LEAD,
  entries: [
    { id: "entity_type/customer", has_refs: true, line: CUSTOMER, file_line: "customer — A paying account." },
    {
      id: "entity_type/sales_order",
      has_refs: false,
      line: "sales_order — An order a customer placed.",
      file_line: "",
    },
    { id: "entity_type/order", has_refs: true, line: ORDER, file_line: "order — One line of a sales order." },
  ],
  first: {
    customer: [{ rest: [], code_only: false, entry: 0, alias: "" }],
    patron: [{ rest: [], code_only: false, entry: 0, alias: "patron" }],
    sale: [{ rest: ["order"], code_only: false, entry: 1, alias: "" }],
    order: [{ rest: [], code_only: true, entry: 2, alias: "" }],
  },
  paths: { [`${REPO}:models/customer.py`]: [0], [`${REPO}:models/order.py`]: [0, 2] },
  complete: true,
  lines_complete: true,
  paths_complete: true,
  prompt_tokens: 250,
};
