# frozen_string_literal: true

require_relative "test_helper"

# The SDKs that map refusal reasons pick an error's class by its reason first, then its
# code, then its HTTP status: each vector gives an error answer and the class, reason and
# carried value read from it. The Python, TypeScript, Go and Rust SDKs read the same file.
class RefusalVectorsTest < LoomTest
  VECTORS = File.expand_path("../../testdata/refusal_vectors.json", __dir__)
  OWN = { "DelegationRequired" => Loom::DelegationRequired, "LabelRefused" => Loom::LabelRefused }.freeze

  # A provider that hands out tokens in turn and records what it was asked.
  class Rotating
    attr_reader :asked

    def initialize(*tokens)
      @tokens = tokens
      @asked = []
    end

    def token(refused)
      @asked << refused
      @tokens.length > 1 ? @tokens.shift : @tokens.first
    end
  end

  def vectors(kind)
    file = JSON.parse(File.read(VECTORS, encoding: "UTF-8"))
    refute_empty file.fetch("description")
    file.fetch("vectors").select { |vector| vector.fetch("kind") == kind }
  end

  def test_each_answer_raises_its_class
    http = vectors("http")
    refute_empty http
    http.each { |vector| check(vector) }
  end

  def check(vector)
    want = vector.fetch("expect")
    name = vector.fetch("name")
    body = JSON.generate(vector.fetch("body"))
    error = Loom::Error.from_response("memory.set", vector.fetch("status"), body, "rid", nil)
    if want.fetch("class").empty?
      assert_kind_of Loom::ERROR_CLASSES.fetch(want.fetch("code"), Loom::Error), error, name
      OWN.each_value { |own| refute_kind_of own, error, name }
    else
      assert_instance_of OWN.fetch(want.fetch("class")), error, name
    end
    assert_equal [want.fetch("reason"), want.fetch("code"), vector.fetch("status")],
                 [error.reason, error.code, error.status], name
    assert_equal want.fetch("consent_link"), error.is_a?(Loom::DelegationRequired) ? error.consent_link : "", name
    assert_equal want.fetch("namespaces"), error.is_a?(Loom::LabelRefused) ? error.namespaces : [], name
    link = vector.dig("body", "detail", "consent_link")
    refute_includes error.message, link, name if link
  end

  def test_a_reason_under_another_code_is_another_refusal
    body = JSON.generate({ detail: { code: "AUTH_INSUFFICIENT", reason: "delegation_required" } })
    error = Loom::Error.from_response("memory.set", 403, body, "rid", nil)
    refute_kind_of Loom::DelegationRequired, error
    assert_equal "delegation_required", error.reason
  end

  def test_a_terminal_401_is_sent_once_and_asks_for_no_fresh_token
    vector = vectors("http").find { |v| v.dig("expect", "terminal") }
    provider = Rotating.new("t1", "t2")
    respond_json(vector.fetch("status"), vector.fetch("body"))
    respond_json(200, { found: false })
    error = assert_raises(Loom::DelegationRequired) { client(token_provider: provider).get("k") }

    assert_equal vector.dig("expect", "consent_link"), error.consent_link
    refute_includes error.to_s, error.consent_link
    assert_equal ["Bearer t1"], @server.requests.map { |r| r.headers["authorization"] }
    assert_equal [nil], provider.asked
  end

  def test_a_terminal_401_is_not_resent_by_a_policy_that_lists_401
    vector = vectors("http").find { |v| v.dig("expect", "terminal") }
    respond_json(vector.fetch("status"), vector.fetch("body"))
    respond_json(200, { found: false })
    loom = client(api_key: "tok", retry_policy: { max_attempts: 3, backoff: 0.0, statuses: [401] },
                  sleeper: ->(_) {})

    assert_raises(Loom::DelegationRequired) { loom.get("k") }
    assert_equal 1, @server.requests.length
  end
end
