package com.clickhouse.loom;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.BooleanNode;
import com.fasterxml.jackson.databind.node.TextNode;

/**
 * What a read the client makes on its own asks of per-item content: the documents Loom serves
 * through their own access lists, as each copy of a source whose items say who may open them, and
 * the memories drawn from them. {@link LoomClient#automaticRead} sends it as {@code
 * include_per_item}, with {@code X-Loom-Read: automatic}. A document search serves no per-item
 * document at {@code OWN} or {@code NONE}.
 */
public enum AutomaticPerItem {
  /** Sends {@code "own"}; the default. */
  OWN(TextNode.valueOf("own")),
  /** Sends {@code false}. */
  NONE(BooleanNode.FALSE),
  /**
   * Sends {@code true}: a document search serves every per-item document the caller's per-item
   * check admits, within each collection's limit.
   */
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
