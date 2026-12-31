package com.clickhouse.loom.springai;

import static org.junit.jupiter.api.Assertions.assertEquals;

import com.fasterxml.jackson.annotation.JsonProperty;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.json.JsonMapper;

/** The adapter and a standalone consumer both run these tests. */
class JacksonCompatibilityTest {
  public record Value(@JsonProperty("wire_name") String name) {}

  @Test
  void springAiJacksonCoreMatchesDatabind() {
    JsonMapper mapper = JsonMapper.builder().build();
    assertEquals(mapper.version().toString(), mapper.tokenStreamFactory().version().toString());
  }

  @Test
  void springAiJacksonAndLoomClientJacksonUseTheSameAnnotations() throws JsonProcessingException {
    Value value = new Value("sample");
    JsonMapper springMapper = JsonMapper.builder().build();
    ObjectMapper loomMapper = new ObjectMapper();

    String json = springMapper.writeValueAsString(value);
    assertEquals("{\"wire_name\":\"sample\"}", json);
    assertEquals(value, springMapper.readValue(json, Value.class));
    assertEquals(value, loomMapper.readValue(json, Value.class));
    assertEquals(json, loomMapper.writeValueAsString(value));
  }
}
