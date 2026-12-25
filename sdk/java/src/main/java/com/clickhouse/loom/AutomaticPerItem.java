package com.clickhouse.loom;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.BooleanNode;
import com.fasterxml.jackson.databind.node.TextNode;

/**
 * What a read the client makes on its own asks of per-item content: the documents Loom serves
 * through their own access lists, as each copy of a source whose items say who may open them, and
 * the memories drawn from them. {@link LoomClient#automaticRead} sends it as {@code
 * include_per_item}, with {@code X-Loom-Read: automatic}.
 */
public enum AutomaticPerItem {
  /** No per-item document, and only the per-item rows the caller wrote; the default. */
  OWN(TextNode.valueOf("own")),
  /** No per-item document or row. */
  NONE(BooleanNode.FALSE),
  /** Every one the caller's per-item check admits, within each collection's limit. */
  ADMITTED(BooleanNode.TRUE);

  private final JsonNode wire;

  AutomaticPerItem(JsonNode wire) {
    this.wire = wire;
  }

  /** The value {@code include_per_item} carries. */
  JsonNode wire() {
    return wire;
  }
}
