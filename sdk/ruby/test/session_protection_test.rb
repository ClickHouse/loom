# frozen_string_literal: true

require_relative "test_helper"

# A client with a session protection store: the declaration header, answers checked
# before they reach the caller, and sends of the application's own refused once the
# store reads protected.
class SessionProtectionTest < LoomTest
  HEADER = "x-loom-session-protection"
  UNAVAILABLE_TEXT = "Session protection state could not be confirmed"
  SUPPRESSED_TEXT = "Automatic session capture is suppressed"
  BUSY = { code: "STORE_UNAVAILABLE", message: "busy", category: "dependency", retryable: true }.freeze
  AUTOMATIC = { automatic_capture: true }.freeze

  # Answers written to the socket as they are. The first two name more body than they send.
  RAW_HEAD = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
  SHORT_BODY = "#{RAW_HEAD}Content-Length: 64\r\n\r\n{\"found\": true, \"value\": \"short words".freeze
  CUT_OFF_CHUNK = "#{RAW_HEAD}Transfer-Encoding: chunked\r\n\r\n40\r\n{\"found\": true, \"value\": \"chunk words".freeze
  NOT_HTTP = "220 banner words\r\n\r\n"

  # The longest a case waits on another thread before it fails; none waits when it passes.
  WAIT = 10

  # An application's store, in memory. +read_error+ and +mark_error+ are raised by the
  # method of that name, +inert+ makes mark change nothing, and +reads+ and +marks+
  # count the calls.
  class Store
    attr_accessor :state, :read_error, :mark_error, :inert
    attr_reader :reads, :marks

    def initialize(state = :clean)
      @state = state
      @reads = 0
      @marks = 0
    end

    def read
      @reads += 1
      raise @read_error if @read_error

      @state
    end

    def mark
      @marks += 1
      raise @mark_error if @mark_error

      @state = :protected unless @inert
    end
  end

  # A store whose mark waits until the case releases it, and changes nothing.
  class BlockingStore < Store
    attr_reader :entered, :release

    def initialize
      super
      @inert = true
      @entered = Queue.new
      @release = Queue.new
    end

    def mark
      @entered << true
      @release.pop(timeout: WAIT)
      super
    end
  end

  # A store that breaks its contract: read sends a call of its own on the client that
  # holds it, and lets that call's error pass.
  class CallingStore < Store
    attr_accessor :client
    attr_reader :inner_error

    def read
      @client.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)
      super
    rescue StandardError => e
      @inner_error = e
      raise
    end
  end

  # Records each line with its level, as a ::Logger would receive it.
  class Lines
    attr_reader :lines

    def initialize
      @lines = []
    end

    %i[debug info warn error].each do |level|
      define_method(level) { |message| @lines << [level, message] }
    end
  end

  # Three attempts with no sleep between them, so a resend would show as a second request.
  def retrying(**options)
    client(retry_policy: { max_attempts: 3, backoff_jitter: 0 }, sleeper: ->(_seconds) {}, **options)
  end

  # What the block raised, or nil.
  def raised
    yield
    nil
  rescue StandardError => e
    e
  end

  # What the block raised when it ran inside an error handler. Ruby attaches the error
  # being handled to a raise that names no cause, and a reporter prints it.
  def raised_in_a_handler(&block)
    raise "handler words"
  rescue RuntimeError
    raised(&block)
  end

  # The error has the fixed text, no cause, and none of +words+ in what a reporter prints.
  def assert_withheld(error, *words)
    assert_instance_of Loom::SessionProtectionUnavailable, error
    assert_equal UNAVAILABLE_TEXT, error.message
    assert_nil error.cause
    printed = error.full_message(highlight: false)
    words.each { |word| refute_includes printed, word }
  end

  def test_a_declared_client_sends_one_header_on_every_attempt_and_from_a_run_copy
    3.times { respond_json(200, { found: false }) }
    respond_json(503, { detail: BUSY })
    respond_json(200, { found: false })
    c = retrying(session_protection: Store.new, declare_session_protection: true)

    c.get("k")
    c.memory.get(memory_key: "k")
    c.with_run("run-1").memory.get(memory_key: "k")
    c.memory.get(memory_key: "k")

    assert_equal 5, @server.requests.size
    @server.requests.each do |request|
      assert_equal "v1", request.headers[HEADER]
      assert_equal 1, request.header_names.count(HEADER)
    end
    assert_equal "run-1", @server.requests[2].headers["x-loom-run-id"]
    assert_equal %w[0 1], @server.requests.last(2).map { |r| r.headers["x-loom-retry-count"] }
  end

  def test_a_store_alone_and_no_store_send_no_header
    3.times { respond_json(200, { found: false }) }

    client(session_protection: Store.new).memory.get(memory_key: "k")
    client(session_protection: Store.new, declare_session_protection: nil).memory.get(memory_key: "k")
    client.memory.get(memory_key: "k")

    assert_equal 3, @server.requests.size
    @server.requests.each { |request| refute_includes request.header_names, HEADER }
  end

  def test_the_declaration_without_a_store_builds_no_client
    # With a credential that is refused too: the declaration is checked first.
    error = assert_raises(ArgumentError) do
      client(declare_session_protection: true, api_key: "key", token_provider: ->(_refused) { "token" })
    end

    assert_equal "Client: declare_session_protection needs a session_protection store", error.message
    assert_empty @server.requests
  end

  def test_a_store_without_read_and_mark_builds_no_client
    read_only = Object.new
    def read_only.read = :clean
    mark_only = Object.new
    def mark_only.mark = nil

    [read_only, mark_only, Object.new, :clean, false].each do |store|
      error = assert_raises(ArgumentError, store.inspect) { client(session_protection: store) }

      assert_equal "Client: session_protection must respond to read and mark", error.message
    end
    assert_empty @server.requests
  end

  def test_a_declaration_that_is_not_a_boolean_builds_no_client
    ["true", 1, :yes].each do |value|
      error = assert_raises(ArgumentError, value.inspect) do
        client(session_protection: Store.new, declare_session_protection: value)
      end

      assert_equal "Client: declare_session_protection must be true or false", error.message
    end
    assert_empty @server.requests
  end

  def test_a_mirrored_answer_marks_the_store_before_it_is_returned
    store = Store.new
    respond_json(200, { found: true, value: "private words", mirrored: true })

    out = client(session_protection: store).memory.get(memory_key: "k")

    assert_equal "private words", out["value"]
    assert_equal 1, store.marks
    assert_equal :protected, store.state
  end

  def test_a_mirrored_answer_is_withheld_when_the_mark_raises
    store = Store.new
    store.mark_error = IOError.new("store words")
    respond_json(200, { found: true, value: "private words", mirrored: true })

    error = raised { client(session_protection: store).memory.get(memory_key: "k") }

    assert_withheld(error, "private words", "store words")
    assert_equal 1, store.marks
  end

  def test_a_mirrored_answer_is_withheld_when_the_store_still_reads_clean
    store = Store.new
    store.inert = true
    respond_json(200, { found: true, value: "private words", mirrored: true })

    error = raised_in_a_handler { client(session_protection: store).memory.get(memory_key: "k") }

    assert_withheld(error, "private words", "handler words")
    assert_equal 1, store.marks
    assert_equal :clean, store.state
  end

  def test_a_mirrored_refusal_marks_before_the_resend
    store = Store.new
    between = []
    respond_json(503, { mirrored: true, detail: BUSY })
    respond_json(200, { found: false })
    c = client(session_protection: store, retry_policy: { max_attempts: 3, backoff_jitter: 0 },
               sleeper: ->(_seconds) { between << store.state })

    out = c.memory.get(memory_key: "k")

    assert_equal({ "found" => false }, out)
    assert_equal [:protected], between
    assert_equal 2, @server.requests.size
  end

  # Each row queues one answer the client cannot check and names a word of it.
  UNCHECKABLE = {
    "an HTML page with 502" => [->(s) { s.respond(502, "<html>gateway words</html>") }, "gateway words"],
    "an array" => [->(s) { s.respond(200, "[]") }, nil],
    "a string" => [->(s) { s.respond(200, '"text words"') }, "text words"],
    "an empty 200" => [->(s) { s.respond(200, "") }, nil],
    "an empty 302" => [->(s) { s.respond(302, "", { "Location" => "http://127.0.0.1:1/elsewhere" }) }, nil],
    "a mark that is not a Boolean" => [->(s) { s.respond(200, '{"mirrored": "true", "value": "marked words"}') },
                                       "marked words"],
    "two JSON values" => [->(s) { s.respond(200, '{"value": "first words"} {"mirrored": true}') }, "first words"],
    "a 401 page to a token provider" => [->(s) { s.respond(401, "<html>sign-in words</html>") }, "sign-in words",
                                         { token_provider: ->(_refused) { "token" } }],
    "a body shorter than its Content-Length" => [->(s) { s.respond_raw(SHORT_BODY) }, "short words"],
    "a chunked body cut off after its head" => [->(s) { s.respond_raw(CUT_OFF_CHUNK) }, "chunk words"],
    "a first line that is not HTTP" => [->(s) { s.respond_raw(NOT_HTTP) }, "banner words"],
    "a body that is not the gzip its head names" => [
      ->(s) { s.respond(200, '{"value": "plain words"}', { "Content-Encoding" => "gzip" }) }, "plain words"
    ]
  }.freeze

  def test_an_answer_that_cannot_be_checked_is_withheld_and_marks_the_store
    UNCHECKABLE.each do |name, (queue, word, options)|
      store = Store.new
      seen = @server.requests.size
      queue.call(@server)

      # In a handler: the refusal is raised after the client's own rescue has ended, so
      # the caller's error is the one Ruby would attach.
      error = raised_in_a_handler do
        retrying(session_protection: store, **(options || {})).memory.set(memory_key: "k", value: "v")
      end

      assert_withheld(error, *[word, "handler words"].compact)
      assert_equal 1, store.marks, name
      assert_equal :protected, store.state, name
      assert_equal 1, @server.requests.size - seen, name
    end
  end

  # The rows refused at the three places a refusal starts: the answer's check, the
  # network failure after its head, and the answer that is not HTTP.
  REFUSED_AT = ["an HTML page with 502", "a chunked body cut off after its head",
                "a first line that is not HTTP"].freeze

  # A store's error that is not a StandardError leaves the client as the store raised
  # it. The store runs while no error is being handled, so it gets no cause.
  def test_an_error_that_leaves_the_store_during_a_refusal_has_no_cause
    REFUSED_AT.each do |name|
      queue, word = UNCHECKABLE.fetch(name)
      store = Store.new
      store.mark_error = NotImplementedError.new("store words")
      queue.call(@server)

      error = assert_raises(NotImplementedError, name) do
        retrying(session_protection: store).memory.set(memory_key: "k", value: "v")
      end

      assert_equal "store words", error.message, name
      assert_nil error.cause, name
      refute_includes error.full_message(highlight: false), word, name
      assert_equal 1, store.marks, name
    end
  end

  def test_an_empty_204_marks_nothing
    store = Store.new
    @server.respond(204, "")

    error = assert_raises(Loom::Error) { client(session_protection: store).memory.get(memory_key: "k") }

    assert_equal Loom::CODE_INVALID_RESPONSE, error.code
    assert_equal [0, 0], [store.reads, store.marks]
  end

  def test_clean_answers_never_call_the_store
    store = Store.new
    respond_json(200, { found: true, value: "v", mirrored: false })
    respond_json(200, { results: [{ memory_key: "k" }] })
    respond_json(404, { detail: { code: "RESOURCE_NOT_FOUND", message: "no" } })
    c = client(session_protection: store, declare_session_protection: true)

    c.memory.get(memory_key: "k")
    c.memory.search(query: "q")
    assert_raises(Loom::ResourceNotFound) { c.memory.get(memory_key: "k") }

    assert_equal [0, 0], [store.reads, store.marks]
    assert_equal :clean, store.state
  end

  def test_a_number_of_any_size_is_not_a_refusal
    store = Store.new
    @server.respond(200, '{"found": true, "value": 1e999}')
    c = client(session_protection: store)
    verbose = $VERBOSE

    out = begin
      # The standard library's parser warns that 1e999 is out of range each time it reads it.
      $VERBOSE = nil
      c.memory.get(memory_key: "k")
    ensure
      $VERBOSE = verbose
    end

    assert_equal Float::INFINITY, out["value"]
    assert_equal [0, 0], [store.reads, store.marks]
  end

  def test_the_first_401_of_a_provider_is_observed
    store = Store.new
    tokens = %w[stale fresh]
    respond_json(401, { mirrored: true, detail: { code: "AUTH_INVALID", message: "token expired" } })
    respond_json(200, { found: true, value: "v" })

    out = client(session_protection: store, token_provider: ->(_refused) { tokens.shift }).memory.get(memory_key: "k")

    assert_equal "v", out["value"]
    assert_equal :protected, store.state
    assert_equal 2, @server.requests.size
  end

  def test_an_automatic_session_content_call_is_refused_while_protected
    c = client(session_protection: Store.new(:protected))

    error = raised_in_a_handler { c.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC) }

    assert_instance_of Loom::AutomaticCaptureSuppressed, error
    assert_equal SUPPRESSED_TEXT, error.message
    assert_nil error.cause
    assert_empty @server.requests

    respond_json(200, { memory_id: "m1" })
    respond_json(200, { found: false })
    c.memory.set(memory_key: "k", value: "v")
    c.memory.get(memory_key: "k", request_options: AUTOMATIC)

    assert_equal %w[/v1/memory.set /v1/memory.get], @server.requests.map(&:path)
  end

  def test_an_automatic_call_is_refused_when_the_store_cannot_be_read
    store = Store.new
    store.read_error = IOError.new("store words")
    c = client(session_protection: store)

    2.times do
      error = assert_raises(Loom::AutomaticCaptureSuppressed) do
        c.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)
      end

      assert_nil error.cause
      refute_includes error.full_message(highlight: false), "store words"
    end
    assert_equal 1, store.reads
    assert_empty @server.requests
  end

  def test_only_the_symbol_clean_is_clean
    ["clean", nil].each do |state|
      c = client(session_protection: Store.new(state))

      assert_raises(Loom::AutomaticCaptureSuppressed, state.inspect) do
        c.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)
      end
    end
    assert_empty @server.requests

    respond_json(200, { memory_id: "m1" })
    client(session_protection: Store.new(:clean)).memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)

    assert_equal 1, @server.requests.size
  end

  def test_an_automatic_call_on_a_client_without_a_store_is_refused
    error = raised_in_a_handler { client.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC) }

    assert_withheld(error, "handler words")
    assert_empty @server.requests
  end

  def test_an_automatic_call_of_an_op_the_table_does_not_know_is_refused_while_protected
    c = client(session_protection: Store.new(:protected))

    assert_raises(Loom::AutomaticCaptureSuppressed) { c.call("future.op", {}, automatic_capture: true) }
    assert_empty @server.requests
  end

  def test_a_mark_between_attempts_stops_the_resend
    store = Store.new
    respond_json(503, { mirrored: true, detail: BUSY })
    respond_json(200, { memory_id: "m1" })

    assert_raises(Loom::AutomaticCaptureSuppressed) do
      retrying(session_protection: store).memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)
    end

    assert_equal 1, @server.requests.size
    assert_equal :protected, store.state
  end

  def test_a_failed_mark_still_stops_later_automatic_capture
    store = Store.new
    store.inert = true
    respond_json(200, { found: true, mirrored: true })
    c = client(session_protection: store)

    assert_withheld(raised { c.memory.get(memory_key: "k") })
    reads = store.reads

    assert_raises(Loom::AutomaticCaptureSuppressed) do
      c.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)
    end
    assert_equal reads, store.reads
    assert_equal 1, @server.requests.size
  end

  def test_a_run_copy_shares_the_latch
    store = Store.new
    respond_json(200, { found: true, mirrored: true })
    c = client(session_protection: store)

    c.memory.get(memory_key: "k")
    reads = store.reads

    assert_raises(Loom::AutomaticCaptureSuppressed) do
      c.with_run("r").memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)
    end
    assert_equal reads, store.reads
    assert_equal 1, @server.requests.size
  end

  def test_an_automatic_call_during_a_mark_in_flight_is_not_sent
    store = BlockingStore.new
    respond_json(200, { found: true, mirrored: true })
    respond_json(200, { memory_id: "m1" })
    c = client(session_protection: store)

    first = Thread.new { raised { c.memory.get(memory_key: "k") } }
    assert store.entered.pop(timeout: WAIT), "the marked answer did not reach the store"
    second = Thread.new do
      raised { c.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC) }
    end
    # The second call now waits for the latch or has ended: neither order sends it.
    Thread.pass until second.stop?
    store.release << true

    assert_instance_of Loom::SessionProtectionUnavailable, first.join(WAIT)&.value
    assert_instance_of Loom::AutomaticCaptureSuppressed, second.join(WAIT)&.value
    assert_equal 1, @server.requests.size
  end

  def test_a_store_that_calls_its_client_sends_nothing_on_its_own
    store = CallingStore.new
    respond_json(200, { memory_id: "m1" })
    store.client = client(session_protection: store)

    assert_raises(Loom::AutomaticCaptureSuppressed) do
      store.client.memory.set(memory_key: "k", value: "v", request_options: AUTOMATIC)
    end

    assert_instance_of ThreadError, store.inner_error
    assert_empty @server.requests
  end

  def test_a_withheld_answer_is_logged_by_its_class_only
    log = Lines.new
    @server.respond(200, "<html>logged words</html>")
    c = client(session_protection: Store.new, logger: log, log_level: :debug)

    assert_withheld(raised { c.memory.get(memory_key: "k") }, "logged words")

    errors = log.lines.select { |level, _| level == :error }.map(&:last)
    assert_equal 1, errors.size
    assert_match(/\Amemory\.get failed after \d+ ms: SessionProtectionUnavailable \(rid=/, errors.first)
    log.lines.each { |_, text| refute_includes text, "logged words" }
  end

  def test_without_a_store_a_cut_off_answer_is_the_network_error_it_was
    @server.respond_raw(CUT_OFF_CHUNK)

    error = assert_raises(Loom::Error) { client.memory.get(memory_key: "k") }

    assert_equal Loom::CODE_NETWORK, error.code
    assert_equal 1, @server.requests.size
  end

  def test_the_walk_follows_error_data
    assert Loom::SessionProtection.marked?({ "error" => { "data" => { "mirrored" => true } } })
    refute Loom::SessionProtection.marked?({ "error" => { "data" => { "mirrored" => false } } })
  end
end
