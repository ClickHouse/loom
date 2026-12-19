// A namespace's declared structure: typed-record schemas and their records, the profile
// schema, the graph's ontology and the category registry.
import { post } from "../api";
import type { Coverage, Identity, RequestOpts } from "../api";

type Scope = Pick<Identity, "org" | "namespace">;
const scope = (id: Scope) => ({ org: id.org, namespace: id.namespace });

// ===== Record schemas =====

export type SchemaFieldType = "string" | "number" | "integer" | "boolean";

export interface SchemaField {
  name: string;
  type: SchemaFieldType;
  required: boolean;
  /** Part of the record's identity: a newer record with the same identity supersedes it. */
  identity: boolean;
}

/** Mirrors `server/memory/api/models_records.py::MemorySchemaSummary`. */
export interface RecordSchema {
  schema_id: string;
  name: string;
  description: string;
  /** `active`, `proposed` until an admin decides, or `rejected`. */
  status: string;
  fields: SchemaField[];
}

export async function listRecordSchemas(id: Scope, opts: RequestOpts = {}): Promise<{ schemas: RecordSchema[] }> {
  // 500 is the server's cap; the answer has no truncated flag, so a longer list is cut silently.
  return post("/v1/memory_schema.list", { ...scope(id), include_proposed: true, limit: 500 }, opts.signal);
}

export async function registerRecordSchema(
  id: Scope,
  name: string,
  description: string,
  fields: SchemaField[],
): Promise<{ name: string; status: string }> {
  return post("/v1/memory_schema.register", { ...scope(id), name, description, fields });
}

export async function decideRecordSchema(
  id: Scope,
  name: string,
  decision: "approve" | "reject",
): Promise<{ status: string; updated: boolean }> {
  return post("/v1/memory_schema.approve", { ...scope(id), name, decision });
}

// ===== Typed records =====

/** Mirrors `server/memory/api/models_records.py::MemoryRecordRow`. */
export interface TypedRecord {
  record_id: string;
  memory_key: string;
  record: Record<string, unknown>;
  status: string;
  valid_at: string | null;
  valid_to: string | null;
  /** Set only by a query at a time: when the version shown was recorded. */
  recorded_at?: string | null;
  /** Set only by a query at a time: `current`, `changed` or `deleted` since. */
  since?: string | null;
  /** Set only by a query with "About the date": `stated`, or `first_write` when the record
   *  states no date. */
  valid_basis?: string | null;
}

export const RECORD_LIMIT = 100;

/** The records of a schema: the active ones, or with a time the records of then.
 *  `known_as_of` is a record time and `as_of` a world time; an answer for a time carries
 *  `coverage`, and one without it is not an answer for the time asked. */
export async function queryRecords(
  id: Scope,
  schemaName: string,
  opts: RequestOpts & { known_as_of?: string | null; as_of?: string | null } = {},
): Promise<{ rows: TypedRecord[]; truncated: boolean; coverage?: Coverage | null }> {
  return post(
    "/v1/memory.record.query",
    {
      ...scope(id),
      schema_name: schemaName,
      limit: RECORD_LIMIT,
      ...(opts.known_as_of ? { known_as_of: opts.known_as_of } : {}),
      ...(opts.as_of ? { as_of: opts.as_of } : {}),
    },
    opts.signal,
  );
}

export async function recordHistory(
  id: Scope,
  recordId: string,
  opts: RequestOpts = {},
): Promise<{ rows: TypedRecord[] }> {
  return post("/v1/memory.record.history", { ...scope(id), record_id: recordId }, opts.signal);
}

/** Mirrors `server/memory/api/models_records.py::MemoryRecordConflictRow`. */
export interface RecordConflict {
  memory_key: string;
  field_name: string;
  prior_value: unknown;
  incoming_value: unknown;
  /** The record the newer one superseded; its history holds what it said. */
  prior_record_id: string;
  incoming_record_id: string;
  detected_at: string | null;
}

export async function recordConflicts(
  id: Scope,
  schemaName: string,
  opts: RequestOpts = {},
): Promise<{ rows: RecordConflict[]; truncated: boolean }> {
  return post(
    "/v1/memory.record.conflicts",
    { ...scope(id), schema_name: schemaName, limit: RECORD_LIMIT },
    opts.signal,
  );
}

// ===== Profile schema =====

export interface ProfileSchema {
  found: boolean;
  json_schema: Record<string, unknown>;
  updated_by: string;
  updated_at: string | null;
}

export async function getProfileSchema(id: Scope, opts: RequestOpts = {}): Promise<ProfileSchema> {
  return post("/v1/profile_schema.get", scope(id), opts.signal);
}

export async function setProfileSchema(id: Scope, jsonSchema: Record<string, unknown>): Promise<ProfileSchema> {
  return post("/v1/profile_schema.set", { ...scope(id), json_schema: jsonSchema });
}

export async function clearProfileSchema(id: Scope): Promise<ProfileSchema> {
  return post("/v1/profile_schema.clear", scope(id));
}

// ===== Ontology =====

export type OntologyKind = "entity_type" | "relation_verb" | "attribute";

/** `seed`: Loom's vocabulary, not stored for the namespace; `namespace`: registered here. */
export type OntologyOrigin = "seed" | "namespace";

export type RelationAuthority = "" | "strong" | "lead";

export type RelationAttributeType = "keyword" | "enum" | "number" | "datetime" | "boolean" | "address";

export interface RelationAttribute {
  name: string;
  type: RelationAttributeType;
  /** The allowed values of an `enum` attribute; empty for any other type. */
  enum: string[];
  /** A link of the relation that leaves the attribute out is refused. */
  required: boolean;
}

/** What a relation verb says about links; memory verbs ignore them. */
export interface RelationFields {
  /** The relation's name read from the other end; "" for none. */
  inverse: string;
  /** "" (links stored as stated) or "<from type>-><to type>". */
  direction: string;
  authority_class: RelationAuthority;
  /** Endpoint types allowed at each end: item, item:<kind>, entity or entity:<kind>; [] allows any. */
  from_types: string[];
  to_types: string[];
  attributes: RelationAttribute[];
  /** Upstream spellings stored under this name. */
  aliases: string[];
}

/** Every relation field at its default: sent for a seed name, the seed relation's fields apply again. */
export const RELATION_DEFAULTS: RelationFields = {
  inverse: "",
  direction: "",
  authority_class: "",
  from_types: [],
  to_types: [],
  attributes: [],
  aliases: [],
};

/** The seed relations' names (server/identity/domain/relation_seed.py; tests/unit/test_relation_seed.py
 *  holds the two equal). A namespace entry of one of them can follow the seed again. */
export const SEED_RELATIONS: readonly string[] = [
  "references",
  "duplicate_of",
  "parent_of",
  "blocks",
  "fixes",
  "reverts",
  "backport_of",
  "caused_by",
  "mentions",
  "member_of",
  "moved_to",
];

export interface OntologyEntry extends Partial<RelationFields> {
  kind: OntologyKind;
  name: string;
  /** `accepted`, `pending` until an admin accepts it, or `tombstoned` (a retired relation). */
  status: string;
  description: string;
  /** A relation's or attribute's `one` or `many`; "" lets the seed list decide. */
  cardinality: string;
  /** "" for a seed entry. */
  created_by: string;
  /** 1970-01-01T00:00:00Z for a seed entry. */
  updated_at: string;
  /** Unset from a server a release behind, which lists the namespace's entries only. */
  origin?: OntologyOrigin;
}

/** The accepted and pending terms, pending first, with the seed relations and the retired
 *  relations, so a retired seed relation can be restored. */
export async function listOntology(id: Scope, opts: RequestOpts = {}): Promise<OntologyEntry[]> {
  const r = await post<{ entries: OntologyEntry[] }>(
    "/v1/namespace.list_ontology",
    { ...scope(id), status: null },
    opts.signal,
  );
  const live = r.entries.filter((e) => e.status !== "tombstoned" || e.kind === "relation_verb");
  return [...live.filter((e) => e.status === "pending"), ...live.filter((e) => e.status !== "pending")];
}

/** POST /v1/namespace.register_ontology: a new term, or a pending one accepted. A
 *  registration replaces the entry's kind, name, description and cardinality as accepted;
 *  a relation's fields, left out, keep their stored values. */
export async function registerOntologyTerm(
  id: Scope,
  term: Pick<OntologyEntry, "kind" | "name" | "description" | "cardinality">,
): Promise<{ registered: boolean }> {
  const { kind, name, description, cardinality } = term;
  return post("/v1/namespace.register_ontology", {
    ...scope(id),
    kind,
    name,
    description,
    cardinality,
    status: "accepted",
  });
}

export interface RelationEntry extends RelationFields {
  name: string;
  description: string;
  cardinality: string;
  /** `pending` waits for an admin's accept, and `tombstoned` retires the relation; links
   *  under either are refused. */
  status: "accepted" | "pending" | "tombstoned";
}

/** A relation's registration: a relation field left out keeps the stored one, or the seed's for
 *  an entry that follows the seed. */
export type RelationRegistration = Omit<RelationEntry, keyof RelationFields> & Partial<RelationFields>;

/** POST /v1/namespace.register_ontology for a relation. A server a release behind names the
 *  relation fields sent in `ignored_args`. */
export async function registerRelation(
  id: Scope,
  entry: RelationRegistration,
): Promise<{ registered: boolean; ignored_args?: string[] }> {
  return post("/v1/namespace.register_ontology", { ...scope(id), kind: "relation_verb", ...entry });
}

// ===== Categories =====

export interface Category {
  category_id: string;
  name: string;
  description: string;
  item_count: number;
}

export async function listCategories(id: Scope, opts: RequestOpts = {}): Promise<Category[]> {
  const r = await post<{ categories: Category[] }>("/v1/namespace.list_categories", scope(id), opts.signal);
  return r.categories;
}

/** `embedded: false` when the embedder failed: the category is stored, but category
 *  search cannot find it until it is registered again. `ifMatchSha256` is the guard:
 *  `absent` refuses a name that is registered, a hash refuses a description other than the
 *  one read, each with 409 `PRECONDITION_FAILED`. `written: false` when the category
 *  already held this description. A server that predates the guard names it in
 *  `ignored_args` and replaces the category. */
export async function registerCategory(
  id: Scope,
  name: string,
  description: string,
  ifMatchSha256?: string,
): Promise<{ category_id: string; embedded: boolean; written?: boolean; ignored_args?: string[] }> {
  return post("/v1/namespace.register_category", {
    ...scope(id),
    name,
    description,
    ...(ifMatchSha256 ? { if_match_sha256: ifMatchSha256 } : {}),
  });
}
