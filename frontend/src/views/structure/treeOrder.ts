/** A term as the tree reads it: an entity type names its parent type. */
export interface TreeTerm {
  kind: string;
  name: string;
  parent_type?: string;
}

/** A term in tree order and how many parent types stand above it among the listed ones. */
export interface Placed<T> {
  entry: T;
  depth: number;
}

/** `entries` with each entity type right after its parent type, the types under one parent type
 *  by name, and how deep each stands; the other terms, and the top-level types, keep their place,
 *  so the caller's order (pending first, kind, name) holds for them. A type whose parent type is
 *  not listed is top-level here, and so is the first listed type of a loop of parent types, which
 *  no top-level type reaches, in its place among the entity types. O(n log n). The CLI's
 *  `loom ontology list --tree` nests its types the same way (`tree_order`,
 *  sdk/python/loom/cli_ontology.py), over the server's kind and name order rather than pending first. */
export function treeOrder<T extends TreeTerm>(entries: readonly T[]): Placed<T>[] {
  const types = new Map<string, T>();
  for (const e of entries) if (e.kind === "entity_type") types.set(e.name, e);
  const parentOf = (e: T) => {
    const parent = e.parent_type ?? "";
    return parent !== e.name && types.has(parent) ? parent : "";
  };
  const children = new Map<string, T[]>();
  for (const e of types.values()) {
    const parent = parentOf(e);
    if (!parent) continue;
    const siblings = children.get(parent);
    if (siblings) siblings.push(e);
    else children.set(parent, [e]);
  }
  for (const siblings of children.values()) siblings.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  // The types on a loop of parent types: a walk up from one comes back to it. Each type has
  // one parent type, so every type is walked once.
  const looped = new Set<string>();
  const walked = new Set<string>();
  for (const start of types.keys()) {
    const path: string[] = [];
    let at = start;
    while (at && !walked.has(at)) {
      walked.add(at);
      path.push(at);
      at = parentOf(types.get(at) as T);
    }
    if (at && path.includes(at)) for (const name of path.slice(path.indexOf(at))) looped.add(name);
  }
  const placed = new Set<string>();
  const out: Placed<T>[] = [];
  const under = (e: T, depth: number) => {
    placed.add(e.name);
    out.push({ entry: e, depth });
    for (const child of children.get(e.name) ?? []) if (!placed.has(child.name)) under(child, depth + 1);
  };
  for (const e of entries) {
    if (e.kind !== "entity_type") out.push({ entry: e, depth: 0 });
    else if (!placed.has(e.name) && (!parentOf(e) || looped.has(e.name))) under(e, 0);
  }
  return out;
}

/** `name` and every entity type of `entries` below it: the types a parent type of `name` must
 *  not be, as it would put `name` above itself. */
export function subtreeOf(entries: readonly TreeTerm[], name: string): Set<string> {
  const out = new Set([name]);
  const children = new Map<string, string[]>();
  for (const e of entries) {
    if (e.kind !== "entity_type" || !e.parent_type) continue;
    const siblings = children.get(e.parent_type);
    if (siblings) siblings.push(e.name);
    else children.set(e.parent_type, [e.name]);
  }
  const walk = [name];
  for (let at = walk.pop(); at !== undefined; at = walk.pop()) {
    for (const child of children.get(at) ?? []) {
      if (out.has(child)) continue;
      out.add(child);
      walk.push(child);
    }
  }
  return out;
}
