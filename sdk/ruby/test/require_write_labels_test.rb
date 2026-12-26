# frozen_string_literal: true

require_relative "test_helper"

# A client built with require_write_labels sends an op that stores content only once
# ops.capabilities reads write_labels "enforced"; until then it raises the not-applied
# error and sends nothing. "enforced" is kept for the client's life, "pending" for 30 s.
class RequireWriteLabelsTest < LoomTest
  SET_ANSWER = { "memory_key" => "k", "memory_id" => "m", "version" => 1 }.freeze

  def capabilities(write_labels)
    body = { "ops" => [] }
    body["write_labels"] = write_labels unless write_labels.nil?
    @server.respond(200, JSON.generate(body))
  end

  def ops
    @server.requests.map { |request| request.path.delete_prefix("/v1/") }
  end

  def test_a_write_is_refused_unsent_while_labels_are_not_enforced
    ["pending", nil, "unknown"].each do |answer|
      @server.requests.clear
      capabilities(answer)
      error = assert_raises(Loom::NotAppliedError) { client(require_write_labels: true).set("k", "v") }

      assert_equal [["write_labels"], false], [error.fields, error.stored?]
      assert_equal ["dependency", true], [error.category, error.retryable]
      assert_equal "memory.set: this server stores writes unlabelled until every replica runs the label release",
                   error.message
      assert_equal ["ops.capabilities"], ops, answer.inspect
    end
  end

  def test_an_enforced_server_is_sent_every_write_after_one_read
    capabilities("enforced")
    3.times { @server.respond(200, JSON.generate(SET_ANSWER)) }
    labelled = client(require_write_labels: true)
    2.times { labelled.set("k", "v") }
    # A copy bound to a run shares the reading.
    labelled.with_run("run-1").set("k", "v")

    assert_equal ["ops.capabilities", "memory.set", "memory.set", "memory.set"], ops
  end

  def test_a_pending_answer_is_read_again_once_it_lapses
    labelled = client(require_write_labels: true)
    clock = 1000.0
    labelled.define_singleton_method(:now) { clock }
    capabilities("pending")
    2.times { assert_raises(Loom::NotAppliedError) { labelled.set("k", "v") } }
    clock += Loom::WRITE_LABELS_PENDING_S
    capabilities("enforced")
    @server.respond(200, JSON.generate(SET_ANSWER))
    labelled.set("k", "v")

    assert_equal ["ops.capabilities", "ops.capabilities", "memory.set"], ops
  end

  def test_no_capabilities_read_without_the_option_or_for_an_op_that_stores_none
    2.times { @server.respond(200, JSON.generate(SET_ANSWER)) }
    client.set("k", "v")
    client(require_write_labels: true).get("k")

    assert_equal ["memory.set", "memory.get"], ops
    assert_equal %w[knowledge.bulk_add knowledge.upsert memory.bulk_set memory.import memory.pin
                    memory.set working_memory.append working_memory.replace working_memory.set],
                 Loom::Generated::STORES_CONTENT
  end

  def test_the_option_has_a_configure_default
    Loom.configure { |c| c.require_write_labels = true }
    capabilities("pending")

    assert_raises(Loom::NotAppliedError) { client.set("k", "v") }
    assert_equal ["ops.capabilities"], ops
  end
end
