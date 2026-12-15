package com.clickhouse.loom;

import static org.junit.jupiter.api.Assertions.assertTimeoutPreemptively;

import com.clickhouse.loom.SessionProtectionVectorsTest.Repeat;
import java.time.Duration;
import java.util.List;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

/**
 * Answers on which JSON and text decoders differ, each with the one outcome the client gives it:
 * nesting at and past the walk's depth, halves of surrogate pairs, bytes that are not UTF-8, a
 * byte order mark, another charset, long numbers, strings and names, and a key written twice.
 */
class SessionProtectionEdgeTest {
  private static final String TEXT_BLOCK = "{\"content\":[{\"type\":\"text\",\"text\":\"";
  private static final String TEXT_BLOCK_END = "\"}]}";

  private static Arguments row(String name, String expect, Object... parts) {
    return Arguments.of(name, expect, List.of(parts));
  }

  private static Repeat times(String unit, int count) {
    return new Repeat(unit, count);
  }

  // In these strings the six characters of an escape are written with two backslashes: with one,
  // the compiler puts the character itself into the body.
  static Stream<Arguments> rows() {
    return Stream.of(
        row("body-nested-512", "clean", "{\"a\":", times("[", 511), times("]", 511), "}"),
        row("body-nested-513", "refused", "{\"a\":", times("[", 512), times("]", 512), "}"),
        row(
            "body-nested-101-marked",
            "mirrored",
            "{\"mirrored\":true,\"a\":",
            times("[", 100),
            times("]", 100),
            "}"),
        row(
            "body-nested-513-marked",
            "refused",
            "{\"mirrored\":true,\"a\":",
            times("[", 512),
            times("]", 512),
            "}"),
        row(
            "body-text-nested-512",
            "clean",
            TEXT_BLOCK + "{\\\"a\\\":",
            times("[", 511),
            times("]", 511),
            "}" + TEXT_BLOCK_END),
        row(
            "body-text-nested-513",
            "refused",
            TEXT_BLOCK + "{\\\"a\\\":",
            times("[", 512),
            times("]", 512),
            "}" + TEXT_BLOCK_END),
        row("body-unpaired-surrogate", "clean", "{\"note\":\"\\ud800\"}"),
        row(
            "body-text-unpaired-surrogates-plain",
            "clean",
            TEXT_BLOCK + "x \\ud800 y \\udc00" + TEXT_BLOCK_END),
        row(
            "body-text-unpaired-surrogate-is-text",
            "clean",
            TEXT_BLOCK + "\\ud800{\\\"mirrored\\\":true}" + TEXT_BLOCK_END),
        row(
            "body-text-unpaired-surrogate-in-object",
            "mirrored",
            TEXT_BLOCK + "{\\\"mirrored\\\":true,\\\"a\\\":\\\"\\ud800\\\"}" + TEXT_BLOCK_END),
        row(
            "body-text-unpaired-surrogate-escape-in-object",
            "mirrored",
            TEXT_BLOCK + "{\\\"mirrored\\\":true,\\\"a\\\":\\\"\\\\ud800\\\"}" + TEXT_BLOCK_END),
        row(
            "body-text-unpaired-surrogate-after-object",
            "refused",
            TEXT_BLOCK + "{\\\"mirrored\\\":true}\\udc00" + TEXT_BLOCK_END),
        // The character and a space are four bytes: 1,048,576 of them are the whole budget.
        row(
            "body-text-unpaired-surrogates-under",
            "clean",
            TEXT_BLOCK,
            times("\\ud800 ", 1_048_576),
            TEXT_BLOCK_END),
        row(
            "body-text-unpaired-surrogates-over",
            "refused",
            TEXT_BLOCK,
            times("\\ud800 ", 1_048_577),
            TEXT_BLOCK_END),
        row("body-invalid-utf8-byte", "refused", "{\"note\":\"", 0xff, "\"}"),
        row(
            "body-invalid-utf8-byte-marked",
            "refused",
            "{\"mirrored\":true,\"note\":\"",
            0xff,
            "\"}"),
        row("body-utf8-cut-sequence", "refused", "{\"note\":\"", 0xc3, "\"}"),
        row("body-utf8-surrogate-bytes", "refused", "{\"note\":\"", 0xed, 0xa0, 0x80, "\"}"),
        row("utf8-overlong", "refused", "{\"note\":\"", 0xc0, 0x80, "\"}"),
        row("body-byte-order-mark", "refused", 0xef, 0xbb, 0xbf, "{\"found\":false}"),
        row("body-byte-order-mark-marked", "refused", 0xef, 0xbb, 0xbf, "{\"mirrored\":true}"),
        row(
            "body-utf16",
            "refused",
            0x7b, 0x00, 0x22, 0x00, 0x61, 0x00, 0x22, 0x00, 0x3a, 0x00, 0x31, 0x00, 0x7d, 0x00),
        row("body-integer-4301-digits", "clean", "{\"n\":", times("1", 4301), "}"),
        row(
            "body-integer-4301-digits-marked",
            "mirrored",
            "{\"mirrored\":true,\"n\":",
            times("1", 4301),
            "}"),
        row(
            "body-text-integer-4301-digits",
            "clean",
            TEXT_BLOCK + "{\\\"n\\\":",
            times("1", 4301),
            "}" + TEXT_BLOCK_END),
        row("repeated-key-last-false", "clean", "{\"mirrored\":true,\"mirrored\":false}"),
        row("repeated-key-last-true", "mirrored", "{\"mirrored\":false,\"mirrored\":true}"),
        row(
            "string-20000001-characters",
            "clean",
            "{\"note\":\"",
            times("x", 20_000_001),
            "\"}"),
        row("name-50001-characters", "clean", "{\"", times("k", 50_001), "\":1}"));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("rows")
  void theAnswerHasItsOneOutcome(String name, String expect, List<Object> parts) {
    SessionProtectionVectorsTest.judge(expect, SessionProtectionVectorsTest.join(parts));
  }

  /** A long integer costs time in proportion to its digits, not to their square. */
  @Test
  void anIntegerOfAMillionDigitsIsReadInTime() {
    byte[] body = SessionProtectionVectorsTest.join(List.of("{\"n\":", times("7", 1_000_000), "}"));

    assertTimeoutPreemptively(
        Duration.ofSeconds(10), () -> SessionProtectionVectorsTest.judge("clean", body));
  }
}
