# frozen_string_literal: true

require_relative "test_helper"

# The walk over a decoded answer gives the outcome every Loom client gives: the vectors
# are the file the other clients read.
class SessionProtectionVectorsTest < Minitest::Test
  VECTORS = File.expand_path("../../testdata/session_protection_vectors.json", __dir__)
  FILE_KEYS = %w[description vectors].freeze
  VECTOR_KEYS = %w[name envelope expect fill].freeze
  FILL_KEYS = %w[key count value text_repeat].freeze
  REPEAT_KEYS = %w[unit count].freeze
  OUTCOMES = %w[mirrored clean refused].freeze

  def known!(object, keys, where)
    assert_kind_of Hash, object, where
    assert_empty object.keys - keys, "#{where} holds a key this reader does not know"
  end

  # The vector's envelope with each fill applied in order. Every element of a filled
  # array is a copy of its own, as a decoded answer holds no object twice.
  def envelope_of(vector)
    envelope = JSON.parse(JSON.generate(vector.fetch("envelope")))
    assert_kind_of Hash, envelope, vector["name"]
    Array(vector["fill"]).each do |fill|
      known!(fill, FILL_KEYS, "a fill of #{vector["name"]}")
      assert envelope.key?(fill.fetch("key")), "#{vector["name"]}: fill names a key the envelope lacks"
      repeat = fill["text_repeat"]
      known!(repeat, REPEAT_KEYS, "text_repeat of #{vector["name"]}") unless repeat.nil?
      value = JSON.generate(fill.fetch("value"))
      envelope[fill["key"]] = Array.new(fill.fetch("count")) do
        copy = JSON.parse(value)
        copy["text"] = repeat.fetch("unit") * repeat.fetch("count") unless repeat.nil?
        copy
      end
    end
    envelope
  end

  # A refusal carries no cause: the parser's error for a text block quotes the block.
  # The walk runs with warnings off: the standard library's parser warns each time it
  # reads a number past the double range, which one vector holds.
  def outcome_of(envelope)
    verbose = $VERBOSE
    $VERBOSE = nil
    ClickHouse::Loom::SessionProtection.marked?(envelope) ? "mirrored" : "clean"
  rescue ClickHouse::Loom::SessionProtectionUnavailable => e
    e.cause.nil? ? "refused" : "refused with a cause"
  ensure
    $VERBOSE = verbose
  end

  def test_each_vector_gives_its_outcome
    file = JSON.parse(File.read(VECTORS, encoding: "UTF-8"))
    known!(file, FILE_KEYS, "the vector file")
    vectors = file.fetch("vectors")
    refute_empty vectors, "the vector file holds no vector"
    names = vectors.map do |vector|
      known!(vector, VECTOR_KEYS, "vector #{vector["name"].inspect}")
      vector.fetch("name")
    end
    assert_equal names.uniq, names, "a vector name is repeated"

    differing = vectors.reject do |vector|
      assert_includes OUTCOMES, vector.fetch("expect"), vector["name"]
      outcome_of(envelope_of(vector)) == vector["expect"]
    end

    assert_empty differing.map { |vector| vector["name"] }
  end
end
