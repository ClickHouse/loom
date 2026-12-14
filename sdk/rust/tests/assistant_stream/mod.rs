use super::*;
use clickhouse_loom::{
    AssistantEvent, AssistantMessage, AssistantOptions, AssistantStreamError, AssistantSupport,
    CallFailure,
};

fn event(value: Value) -> String {
    format!("data: {value}\n\n")
}
fn delta(text: &str) -> String {
    event(
        json!({"object": "chat.completion.chunk", "id": "run-1", "model": "model",
        "choices": [{"delta": {"content": text}}]}),
    )
}
fn sse(body: &str) -> String {
    response(
        200,
        body,
        "Content-Type: text/event-stream\r\nX-Request-Id: served-id\r\n",
    )
}

async fn cancel_pending_next(stream: &mut clickhouse_loom::AssistantStream) {
    let mut next = std::pin::pin!(stream.next());
    let result = std::future::poll_fn(|cx| {
        std::task::Poll::Ready(std::future::Future::poll(next.as_mut(), cx))
    })
    .await;
    assert!(result.is_pending());
}

enum Action {
    Bytes(Vec<u8>),
    Finish,
    Close,
}

/// The peer waits for the consumer to release each chunk and observes disconnect.
struct Peer {
    #[cfg(feature = "blocking")]
    listener: TcpListener,
    url: String,
    request: Option<tokio::sync::oneshot::Receiver<Request>>,
    commands: std::sync::mpsc::Sender<Action>,
    closed: Option<tokio::sync::oneshot::Receiver<bool>>,
    worker: Option<JoinHandle<()>>,
}

impl Peer {
    fn new() -> Self {
        Self::with_status(200)
    }

    fn with_status(status: u16) -> Self {
        Self::with_header_delay(status, Duration::ZERO)
    }

    fn with_header_delay(status: u16, header_delay: Duration) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        listener.set_nonblocking(true).unwrap();
        let (request_tx, request) = tokio::sync::oneshot::channel();
        let (closed_tx, closed) = tokio::sync::oneshot::channel();
        let (commands, receive) = std::sync::mpsc::channel();
        let acceptor = listener.try_clone().unwrap();
        let worker = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut socket = loop {
                match acceptor.accept() {
                    Ok((socket, _)) => break socket,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        if Instant::now() >= deadline {
                            return;
                        }
                        thread::park_timeout(Duration::from_millis(2));
                    }
                    Err(error) => panic!("{error}"),
                }
            };
            socket.set_nonblocking(false).unwrap();
            socket
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            socket
                .set_write_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let request = read_request(&mut socket);
            thread::sleep(header_delay);
            socket.write_all(format!("HTTP/1.1 {status} Response\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nX-Request-Id: served-id\r\n\r\n").as_bytes()).unwrap();
            let _ = request_tx.send(request);
            while let Ok(action) = receive.recv_timeout(Duration::from_secs(5)) {
                match action {
                    Action::Bytes(bytes) => {
                        let frame = format!("{:x}\r\n", bytes.len());
                        if socket
                            .write_all(frame.as_bytes())
                            .and_then(|_| socket.write_all(&bytes))
                            .and_then(|_| socket.write_all(b"\r\n"))
                            .is_err()
                        {
                            break;
                        }
                    }
                    Action::Finish => {
                        let _ = socket.write_all(b"0\r\n\r\n");
                        break;
                    }
                    Action::Close => break,
                }
            }
            let mut byte = [0];
            let disconnected = match socket.read(&mut byte) {
                Ok(0) => true,
                Err(error) => matches!(
                    error.kind(),
                    std::io::ErrorKind::ConnectionReset | std::io::ErrorKind::BrokenPipe
                ),
                _ => false,
            };
            let _ = closed_tx.send(disconnected);
        });
        Self {
            #[cfg(feature = "blocking")]
            listener,
            url,
            request: Some(request),
            commands,
            closed: Some(closed),
            worker: Some(worker),
        }
    }

    fn client(&self) -> Client {
        Client::builder("org", "ns", "bot")
            .base_url(&self.url)
            .api_key("token")
            .timeout(Duration::from_millis(100))
            .build()
            .unwrap()
    }

    fn send(&self, bytes: impl Into<String>) {
        self.commands
            .send(Action::Bytes(bytes.into().into_bytes()))
            .unwrap();
    }

    async fn disconnected(&mut self) {
        self.commands.send(Action::Close).unwrap();
        assert!(
            tokio::time::timeout(Duration::from_secs(3), self.closed.take().unwrap())
                .await
                .unwrap()
                .unwrap()
        );
    }
}

#[tokio::test]
async fn empty_client_namespace_uses_token_default_and_rejects_blank_override() {
    for namespace in ["", "ns"] {
        let server = Server::new(vec![sse(&format!("{}data: [DONE]\n\n", delta("ok")))]);
        let client = Client::builder("org", namespace, "bot")
            .base_url(&server.url)
            .api_key("token")
            .build()
            .unwrap();
        assert_eq!(client.assistant().ask("q").await.unwrap().text, "ok");
        let request = server.request().await;
        assert_eq!(
            request.headers.get("x-loom-namespace").map(String::as_str),
            (!namespace.is_empty()).then_some(namespace)
        );
        for blank in ["", " "] {
            assert!(matches!(
                client
                    .assistant()
                    .stream_with_options("q", AssistantOptions::default().namespace(blank))
                    .await,
                Err(CallFailure {
                    error: Error::Input(_),
                    ..
                })
            ));
        }
    }
}

#[tokio::test]
async fn error_body_chunks_share_one_timeout_budget() {
    for total_timeout in [None, Some(Duration::from_millis(80))] {
        let mut peer = Peer::with_status(503);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .timeout(Duration::from_millis(150))
            .build()
            .unwrap();
        let mut options = AssistantOptions::default();
        options.total_timeout = total_timeout;
        let reader =
            tokio::spawn(async move { client.assistant().ask_with_options("q", options).await });
        peer.request.take().unwrap().await.unwrap();
        // Each chunk arrives within the client timeout; the whole body does not.
        for _ in 0..6 {
            let _ = peer.commands.send(Action::Bytes(b" ".to_vec()));
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _ = peer.commands.send(Action::Bytes(b"{}".to_vec()));
        let _ = peer.commands.send(Action::Finish);
        let failure = reader.await.unwrap().unwrap_err();
        assert!(matches!(failure.error, Error::Timeout), "{failure:?}");
        let metadata = failure.metadata.unwrap();
        assert_eq!(metadata.status, Some(503));
        assert_eq!(metadata.request_id, "served-id");
        assert!(peer.closed.take().unwrap().await.unwrap());
    }
}

#[tokio::test]
async fn error_body_deadline_includes_headers_and_honors_shorter_total_timeout() {
    for (header_delay, total_timeout, upper_bound) in [
        (
            Duration::from_millis(600),
            None,
            Duration::from_millis(1300),
        ),
        (
            Duration::ZERO,
            Some(Duration::from_millis(150)),
            Duration::from_millis(400),
        ),
    ] {
        let mut peer = Peer::with_header_delay(503, header_delay);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .timeout(Duration::from_secs(1))
            .build()
            .unwrap();
        let mut options = AssistantOptions::default();
        options.total_timeout = total_timeout;
        let reader = tokio::spawn(async move {
            let started = Instant::now();
            let result = client.assistant().ask_with_options("q", options).await;
            (started.elapsed(), result)
        });
        peer.request.take().unwrap().await.unwrap();
        for _ in 0..12 {
            let _ = peer.commands.send(Action::Bytes(b" ".to_vec()));
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        let _ = peer.commands.send(Action::Bytes(b"{}".to_vec()));
        let _ = peer.commands.send(Action::Finish);
        let (elapsed, result) = reader.await.unwrap();
        let failure = result.unwrap_err();
        assert!(matches!(failure.error, Error::Timeout), "{failure:?}");
        assert!(elapsed < upper_bound, "response took {elapsed:?}");
        assert_eq!(failure.metadata.unwrap().status, Some(503));
        assert!(peer.closed.take().unwrap().await.unwrap());
    }
}

#[tokio::test]
async fn missing_sse_status_defaults_to_503_without_losing_api_detail() {
    let server = Server::new(vec![
        sse(&event(json!({"error": {
        "code": "BACKEND_UNAVAILABLE", "message": "failed", "retryable": true,
        "category": "dependency"}}))),
        routes::unused_response(),
    ]);
    let mut stream = server.client().assistant().stream("q").await.unwrap();
    let failure = stream.next().await.unwrap().unwrap_err();
    assert_eq!(failure.metadata.unwrap().status, Some(200));
    let Error::Api(error) = failure.error else {
        panic!()
    };
    assert_eq!(error.status, 503);
    assert_eq!(error.code, "BACKEND_UNAVAILABLE");
    assert_eq!(error.message, "failed");
    assert_eq!(error.request_id.as_deref(), Some("served-id"));
    assert_eq!(error.detail["category"], "dependency");
    assert!(stream.next().await.is_none());
    server.request().await;
    assert!(tokio::time::timeout(
        Duration::from_millis(30),
        server.requests.lock().await.recv()
    )
    .await
    .is_err());
    for status in [json!(null), json!("503"), json!(200), json!(600)] {
        let server = Server::new(vec![sse(&event(json!({"error": {"status": status}})))]);
        assert!(matches!(
            server
                .client()
                .assistant()
                .ask("q")
                .await
                .unwrap_err()
                .error,
            Error::Stream(AssistantStreamError::Protocol)
        ));
    }
}

#[tokio::test]
async fn cancelling_pending_network_read_retains_its_expired_timer() {
    let mut peer = Peer::new();
    let mut stream = peer
        .client()
        .assistant()
        .stream_with_options(
            "q",
            AssistantOptions::default().read_timeout(Duration::from_secs(1)),
        )
        .await
        .unwrap();
    cancel_pending_next(&mut stream).await;
    tokio::time::sleep(Duration::from_millis(1050)).await;
    assert!(matches!(
        tokio::time::timeout(Duration::from_millis(100), stream.next())
            .await
            .expect("cancelled read must retain its expired timer")
            .unwrap()
            .unwrap_err()
            .error,
        Error::Timeout
    ));
    assert!(stream.next().await.is_none());
    peer.disconnected().await;
}

#[tokio::test]
async fn heartbeat_bytes_reset_read_timeout_and_count_toward_body_limit() {
    for limited in [false, true] {
        let mut peer = Peer::new();
        let mut stream = peer
            .client()
            .assistant()
            .stream_with_options(
                "q",
                AssistantOptions::default()
                    .read_timeout(Duration::from_millis(150))
                    .max_stream_bytes(if limited { 10 } else { 1000 }),
            )
            .await
            .unwrap();
        let reader = tokio::spawn(async move { stream.next().await.unwrap().unwrap_err() });
        for _ in 0..if limited { 2 } else { 4 } {
            peer.send(": hb\n\n");
            tokio::time::sleep(Duration::from_millis(50)).await;
            if !limited {
                assert!(!reader.is_finished());
            }
        }
        let error = reader.await.unwrap();
        assert!(if limited {
            matches!(error.error, Error::Stream(AssistantStreamError::BodyLimit))
        } else {
            matches!(error.error, Error::Timeout)
        });
        peer.disconnected().await;
    }
}

impl Drop for Peer {
    fn drop(&mut self) {
        let _ = self.commands.send(Action::Close);
        if let Some(worker) = self.worker.take() {
            worker.join().unwrap();
        }
    }
}

#[tokio::test]
async fn text_arrives_before_completion_and_done_closes_without_http_eof() {
    let mut peer = Peer::new();
    let client = peer.client();
    let mut stream = client
        .assistant()
        .stream_with_options(
            "question",
            AssistantOptions::default()
                .history(vec![AssistantMessage::assistant("history")])
                .namespace("eng")
                .request_id("custom-id"),
        )
        .await
        .unwrap();
    drop(client);
    let request = peer.request.take().unwrap().await.unwrap();
    assert_eq!(request.line, "POST /v1/assistant/chat/completions HTTP/1.1");
    assert_eq!(request.headers["accept"], "text/event-stream");
    assert_eq!(request.headers["x-loom-namespace"], "eng");
    assert_eq!(request.headers["x-request-id"], "custom-id");
    assert_eq!(request.headers["authorization"], "Bearer token");
    assert_eq!(
        request.body,
        json!({"stream": true, "messages": [
            {"role": "assistant", "content": "history"}, {"role": "user", "content": "question"}
        ]})
    );
    peer.send(format!(
        "{}{}",
        event(json!({"mirrored": true})),
        delta("first")
    ));
    assert_eq!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Mirrored
    );
    assert_eq!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Text("first".into())
    );
    // More time than the ordinary timeout passes before the peer releases completion.
    tokio::time::sleep(Duration::from_millis(150)).await;
    peer.send(format!("{}data: [DONE]\n\n", delta(" second")));
    assert_eq!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Text(" second".into())
    );
    let AssistantEvent::Answer(answer) = stream.next().await.unwrap().unwrap() else {
        panic!()
    };
    assert_eq!(answer.text, "first second");
    assert_eq!(answer.run_id, "run-1");
    assert!(answer.mirrored);
    assert!(stream.next().await.is_none());
    assert_eq!(stream.metadata().request_id, "served-id");
    peer.disconnected().await;
}

#[tokio::test]
async fn ask_folds_usage_citations_final_steps_and_additive_defaults() {
    let body = format!(
        "{}{}{}{}data: [DONE]\n\n",
        delta(""),
        event(json!({"object": "loom.step", "op": "memory.search"})),
        event(json!({"object": "chat.completion.chunk", "usage": {
            "prompt_tokens": 9007199254740993u64, "completion_tokens": 7}})),
        event(json!({"object": "loom.citations", "citations": [{
            "kind": "memory", "text": "quote", "ref": "ref-1", "verified": true}],
            "support": "supported", "unknown_names": ["imagined.op"],
            "steps": [{"op": "memory.search", "text": "found", "ok": true}], "steps_cut": true}))
    );
    let server = Server::new(vec![sse(&body)]);
    let result = server
        .client()
        .assistant()
        .ask_with_options("q", AssistantOptions::default())
        .await
        .unwrap();
    assert_eq!(result.data.text, "");
    assert_eq!(result.data.prompt_tokens, 9007199254740993u64);
    assert_eq!(result.data.completion_tokens, 7);
    assert_eq!(result.data.citations[0].r#ref, "ref-1");
    assert_eq!(result.data.support, AssistantSupport::Supported);
    assert_eq!(result.data.steps[0].text, "found");
    assert_eq!(result.data.unknown_names, ["imagined.op"]);
    assert!(result.data.steps_cut);
    assert_eq!(result.metadata.attempts, 1);
}

#[tokio::test]
async fn invalid_known_payloads_and_truncation_emit_one_terminal_failure() {
    for (body, expected) in [
        ("data: not-json\n\n".into(), AssistantStreamError::Protocol),
        ("data: []\n\n".into(), AssistantStreamError::Protocol),
        (
            event(json!({"object": "chat.completion.chunk", "choices": "invalid"})),
            AssistantStreamError::Protocol,
        ),
        (
            event(json!({"object": "chat.completion.chunk", "usage": {"prompt_tokens": -1}})),
            AssistantStreamError::Protocol,
        ),
        (
            event(
                json!({"object": "loom.citations", "citations": [{"kind": "unknown", "text": "x"}]}),
            ),
            AssistantStreamError::Protocol,
        ),
        ("data: [DONE]\n\n".into(), AssistantStreamError::Incomplete),
        (delta("partial"), AssistantStreamError::Incomplete),
        (
            format!("{}{}", delta("partial"), event(json!({"mirrored": true}))),
            AssistantStreamError::LateMirrored,
        ),
    ] {
        let server = Server::new(vec![sse(&body), routes::unused_response()]);
        let mut stream = server.client().assistant().stream("q").await.unwrap();
        loop {
            let item = stream.next().await.expect("terminal error");
            if let Err(error) = item {
                assert!(
                    matches!(error.error, Error::Stream(ref actual) if *actual == expected),
                    "{error:?}"
                );
                assert_eq!(error.metadata.unwrap().status, Some(200));
                break;
            }
        }
        assert!(stream.next().await.is_none());
        server.request().await;
        assert!(tokio::time::timeout(
            Duration::from_millis(30),
            server.requests.lock().await.recv()
        )
        .await
        .is_err());
    }
}

#[tokio::test]
async fn sse_error_preserves_http_metadata_and_never_resends_logical_401_or_429() {
    for status in [401, 429, 503] {
        let body = format!(
            "{}{}",
            delta("partial"),
            event(json!({"error": {
            "status": status, "code": "BACKEND_UNAVAILABLE", "message": "provider failed",
            "retryable": true, "category": "dependency"}}))
        );
        let server = Server::new(vec![sse(&body), routes::unused_response()]);
        let mut stream = server.client().assistant().stream("q").await.unwrap();
        assert!(matches!(
            stream.next().await.unwrap().unwrap(),
            AssistantEvent::Text(_)
        ));
        let error = stream.next().await.unwrap().unwrap_err();
        assert_eq!(error.metadata.unwrap().status, Some(200));
        let Error::Api(error) = error.error else {
            panic!()
        };
        assert_eq!(error.status, status);
        assert_eq!(error.request_id.as_deref(), Some("served-id"));
        assert!(stream.next().await.is_none());
        server.request().await;
        assert!(tokio::time::timeout(
            Duration::from_millis(30),
            server.requests.lock().await.recv()
        )
        .await
        .is_err());
    }
}

#[tokio::test]
async fn preaccept_failures_only_pace_explicit_429() {
    for first in [
        "close".into(),
        response(503, "{}", ""),
        response(429, "{}", ""),
    ] {
        let server = Server::new(vec![first, routes::unused_response()]);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("token")
            .pacing(false)
            .build()
            .unwrap();
        let error = match client.assistant().stream("q").await {
            Ok(_) => panic!("unexpected stream"),
            Err(error) => error,
        };
        assert_eq!(error.metadata.unwrap().attempts, 1);
        server.request().await;
        assert!(tokio::time::timeout(
            Duration::from_millis(30),
            server.requests.lock().await.recv()
        )
        .await
        .is_err());
    }
    let server = Server::new(vec![
        response(429, "{}", "Retry-After: 0.001\r\n"),
        sse(&format!("{}data: [DONE]\n\n", delta("ok"))),
    ]);
    let result = server
        .client()
        .assistant()
        .ask_with_options("q", AssistantOptions::default())
        .await
        .unwrap();
    assert_eq!(result.metadata.attempts, 2);
}

#[tokio::test]
async fn refreshes_once_on_explicit_http_401_and_keeps_request_id() {
    struct Provider;
    impl clickhouse_loom::CredentialProvider for Provider {
        fn token(&self) -> clickhouse_loom::CredentialFuture<'_> {
            Box::pin(async { Ok("old".into()) })
        }
        fn refresh<'a>(&'a self, _: &'a str) -> clickhouse_loom::CredentialFuture<'a> {
            Box::pin(async { Ok("new".into()) })
        }
    }
    for final_status in [200, 401] {
        let final_response = if final_status == 200 {
            sse(&format!("{}data: [DONE]\n\n", delta("ok")))
        } else {
            response(401, "{}", "")
        };
        let server = Server::new(vec![
            response(401, "{}", ""),
            final_response,
            routes::unused_response(),
        ]);
        let client = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .credential_provider(Provider)
            .build()
            .unwrap();
        let result = client
            .assistant()
            .ask_with_options("q", AssistantOptions::default())
            .await;
        let attempts = if final_status == 200 {
            result.unwrap().metadata.attempts
        } else {
            result.unwrap_err().metadata.unwrap().attempts
        };
        assert_eq!(attempts, 2);
        let first = server.request().await;
        let second = server.request().await;
        assert_eq!(first.headers["authorization"], "Bearer old");
        assert_eq!(second.headers["authorization"], "Bearer new");
        assert_eq!(
            first.headers["x-request-id"],
            second.headers["x-request-id"]
        );
        assert!(tokio::time::timeout(
            Duration::from_millis(30),
            server.requests.lock().await.recv()
        )
        .await
        .is_err());
    }
}

#[tokio::test]
async fn total_deadline_bounds_auth_headers_and_pacing_with_available_metadata() {
    struct SlowProvider;
    impl clickhouse_loom::CredentialProvider for SlowProvider {
        fn token(&self) -> clickhouse_loom::CredentialFuture<'_> {
            Box::pin(async {
                tokio::time::sleep(Duration::from_secs(5)).await;
                Ok("token".into())
            })
        }
    }
    let client = Client::builder("org", "ns", "bot")
        .base_url("http://127.0.0.1:1")
        .credential_provider(SlowProvider)
        .build()
        .unwrap();
    let result = client
        .assistant()
        .stream_with_options(
            "q",
            AssistantOptions::default().total_timeout(Duration::from_millis(10)),
        )
        .await;
    assert!(matches!(
        result,
        Err(CallFailure {
            error: Error::Timeout,
            metadata: None,
            ..
        })
    ));
    let result = client.assistant().stream(" ").await;
    assert!(matches!(
        result,
        Err(CallFailure {
            error: Error::Input(_),
            metadata: None,
            ..
        })
    ));

    for first in ["hold".into(), response(429, "{}", "Retry-After: 1\r\n")] {
        let server = Server::new(vec![first, routes::unused_response()]);
        let result = server
            .client()
            .assistant()
            .stream_with_options(
                "q",
                AssistantOptions::default().total_timeout(Duration::from_millis(15)),
            )
            .await;
        let error = match result {
            Ok(_) => panic!(),
            Err(error) => error,
        };
        assert!(matches!(error.error, Error::Timeout));
        assert_eq!(error.metadata.unwrap().attempts, 1);
    }
}

#[tokio::test]
async fn ordinary_routes_uploads_operations_and_clones_keep_timeout_overrides() {
    use clickhouse_loom::{CallOptions, RouteRequest};
    let server = Server::new(vec![
        format!("delayed:{}", response(200, "{}", "")),
        format!("delayed:{}", response(200, "{}", "")),
        format!(
            "delayed:{}",
            response(200, r#"{"found":false,"version":1}"#, "")
        ),
        format!(
            "delayed:{}",
            response(200, r#"{"found":false,"version":1}"#, "")
        ),
    ]);
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("token")
        .timeout(Duration::from_millis(20))
        .retry(RetryPolicy::disabled())
        .build()
        .unwrap();
    assert!(
        matches!(client.request(RouteRequest::get("/v1/whoami")).await,
        Err(Error::Transport(ref error)) if error.is_timeout())
    );
    let cloned = client.with_retry(RetryPolicy::disabled()).unwrap();
    cloned
        .request_with_options(
            RouteRequest::post("/v1/knowledge.upload")
                .bytes("application/octet-stream", vec![1, 2, 3]),
            CallOptions::default().timeout(Duration::from_secs(2)),
        )
        .await
        .unwrap();
    assert!(matches!(cloned.get("key").await,
        Err(Error::Transport(ref error)) if error.is_timeout()));
    cloned
        .get_with_options(
            "key",
            CallOptions::default().timeout(Duration::from_secs(2)),
        )
        .await
        .unwrap();
}

#[tokio::test]
async fn bounds_include_comments_unfinished_frames_and_error_bodies() {
    for (body, options, expected) in [
        (
            ": heartbeat never ends".into(),
            AssistantOptions::default().max_stream_bytes(5),
            AssistantStreamError::BodyLimit,
        ),
        (
            "data: unfinished".into(),
            AssistantOptions::default().max_stream_bytes(5),
            AssistantStreamError::BodyLimit,
        ),
        (
            delta("世界"),
            AssistantOptions::default().max_text_bytes(5),
            AssistantStreamError::TextLimit,
        ),
    ] {
        let server = Server::new(vec![sse(&body)]);
        let mut stream = server
            .client()
            .assistant()
            .stream_with_options("q", options)
            .await
            .unwrap();
        assert!(matches!(stream.next().await.unwrap().unwrap_err().error,
            Error::Stream(actual) if actual == expected));
        assert!(stream.next().await.is_none());
    }
    let server = Server::new(vec![response(503, "long error", "")]);
    let result = server
        .client()
        .assistant()
        .stream_with_options("q", AssistantOptions::default().max_stream_bytes(4))
        .await;
    assert!(matches!(
        result,
        Err(CallFailure {
            error: Error::Stream(AssistantStreamError::BodyLimit),
            ..
        })
    ));
}

#[tokio::test]
async fn read_timeout_slow_consumers_total_deadline_and_pending_next_cancellation() {
    let mut peer = Peer::new();
    let mut stream = peer
        .client()
        .assistant()
        .stream_with_options(
            "q",
            AssistantOptions::default().read_timeout(Duration::from_millis(30)),
        )
        .await
        .unwrap();
    peer.send(delta("first"));
    assert!(matches!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Text(_)
    ));
    tokio::time::sleep(Duration::from_millis(60)).await;
    peer.send(delta("second"));
    assert!(matches!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Text(_)
    ));
    assert!(
        tokio::time::timeout(Duration::from_millis(5), stream.next())
            .await
            .is_err()
    );
    peer.send("data: [DONE]\n\n");
    assert!(matches!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Answer(_)
    ));
    peer.disconnected().await;

    let mut peer = Peer::new();
    let mut stream = peer
        .client()
        .assistant()
        .stream_with_options(
            "q",
            AssistantOptions::default().read_timeout(Duration::from_millis(20)),
        )
        .await
        .unwrap();
    assert!(matches!(
        stream.next().await.unwrap().unwrap_err().error,
        Error::Timeout
    ));
    assert!(stream.next().await.is_none());
    peer.disconnected().await;

    for paused in [true, false] {
        let mut peer = Peer::new();
        let mut stream = peer
            .client()
            .assistant()
            .stream_with_options(
                "q",
                AssistantOptions::default().total_timeout(Duration::from_millis(30)),
            )
            .await
            .unwrap();
        if paused {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert!(matches!(
            tokio::time::timeout(Duration::from_secs(1), stream.next())
                .await
                .unwrap()
                .unwrap()
                .unwrap_err()
                .error,
            Error::Timeout
        ));
        peer.disconnected().await;
    }
}

#[tokio::test]
async fn drop_pending_stream_disconnects_and_validation_precedes_credentials() {
    let mut peer = Peer::new();
    let mut stream = peer.client().assistant().stream("q").await.unwrap();
    assert!(
        tokio::time::timeout(Duration::from_millis(5), stream.next())
            .await
            .is_err()
    );
    drop(stream);
    peer.disconnected().await;
    let client = Client::builder("", "", "bot")
        .base_url("http://127.0.0.1:1")
        .api_key("token")
        .build()
        .unwrap();
    for options in [
        AssistantOptions::default(),
        AssistantOptions::default().history(vec![AssistantMessage::user("old question")]),
    ] {
        let result = client
            .assistant()
            .stream_with_options(" \n ", options)
            .await;
        assert!(matches!(
            result,
            Err(CallFailure {
                error: Error::Input(_),
                metadata: None,
                ..
            })
        ));
    }
}

#[tokio::test]
async fn unknown_objects_and_support_are_additive() {
    let body = format!(
        "{}{}{}data: [DONE]\n\n",
        event(json!({"object": "future", "choices": "unknown"})),
        delta("ok"),
        event(json!({"object": "loom.citations", "support": "future"}))
    );
    let server = Server::new(vec![sse(&body)]);
    let answer = server.client().assistant().ask("q").await.unwrap();
    assert_eq!(answer.text, "ok");
    assert_eq!(answer.support, AssistantSupport::Unchecked);
    assert!(answer.steps.is_empty());
}

fn flagged_stream() -> String {
    sse(&format!(
        "{}{}data: [DONE]\n\n",
        event(json!({"mirrored": true})),
        delta("private-text")
    ))
}

#[tokio::test]
async fn a_flagged_stream_marks_the_store_before_any_text() {
    use session_protection::{protected_client, TestStore};

    let server = Server::new(vec![flagged_stream(), flagged_stream()]);
    let store = TestStore::clean();
    let client = protected_client(&server, &store, true);
    let mut stream = client.assistant().stream("q").await.unwrap();
    assert_eq!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Mirrored
    );
    assert_eq!(store.marks(), 1);
    assert!(store.is_protected());
    assert_eq!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Text("private-text".into())
    );
    assert!(matches!(
        stream.next().await.unwrap().unwrap(),
        AssistantEvent::Answer(_)
    ));
    let answer = client.assistant().ask("q").await.unwrap();
    assert!(answer.mirrored);
    assert_eq!(answer.text, "private-text");
}

#[tokio::test]
async fn a_flagged_stream_yields_no_text_when_the_mark_fails() {
    use session_protection::{protected_client, TestStore};

    let server = Server::new(vec![flagged_stream()]);
    let store = TestStore::clean();
    store.fail_mark.store(true, Ordering::SeqCst);
    let client = protected_client(&server, &store, true);
    let mut stream = client.assistant().stream("q").await.unwrap();
    let failure = stream.next().await.unwrap().unwrap_err();
    assert!(
        matches!(failure.error, Error::SessionProtectionUnavailable),
        "{failure}"
    );
    assert!(!format!("{failure} {failure:?}").contains("private-text"));
    assert!(stream.next().await.is_none());
}

#[tokio::test]
async fn a_stream_event_that_is_not_a_json_object_is_withheld_and_protects() {
    use session_protection::{protected_client, TestStore};

    for data in ["[\"private-text\"]", "private-text"] {
        let body = format!("data: {data}\n\n{}data: [DONE]\n\n", delta("later"));
        let server = Server::new(vec![sse(&body)]);
        let store = TestStore::clean();
        let client = protected_client(&server, &store, true);
        let mut stream = client.assistant().stream("q").await.unwrap();
        let failure = stream.next().await.unwrap().unwrap_err();
        assert!(
            matches!(failure.error, Error::SessionProtectionUnavailable),
            "{data}: {failure}"
        );
        assert!(store.is_protected(), "{data}");
        assert!(stream.next().await.is_none(), "{data}");
    }
}

#[cfg(feature = "blocking")]
mod blocking_tests {
    use super::*;

    #[test]
    fn error_body_chunks_share_one_timeout_budget() {
        let mut peer = Peer::with_status(503);
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .timeout(Duration::from_millis(150))
            .build()
            .unwrap();
        let reader = thread::spawn(move || client.assistant().ask("q"));
        peer.request.take().unwrap().blocking_recv().unwrap();
        for _ in 0..6 {
            let _ = peer.commands.send(Action::Bytes(b" ".to_vec()));
            thread::park_timeout(Duration::from_millis(50));
        }
        let _ = peer.commands.send(Action::Bytes(b"{}".to_vec()));
        let _ = peer.commands.send(Action::Finish);
        let failure = reader.join().unwrap().unwrap_err();
        assert!(matches!(failure.error, Error::Timeout), "{failure:?}");
        assert_eq!(failure.metadata.unwrap().status, Some(503));
        assert!(peer.closed.take().unwrap().blocking_recv().unwrap());
    }

    #[test]
    fn unfinished_last_owner_drop_before_and_after_text_is_bounded() {
        for after_text in [false, true] {
            let mut peer = Peer::new();
            let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
                .base_url(&peer.url)
                .api_key("token")
                .build()
                .unwrap();
            let mut stream = client.assistant().stream("q").unwrap();
            drop(client);
            if after_text {
                peer.send(delta("first"));
                assert!(matches!(
                    stream.next().unwrap().unwrap(),
                    AssistantEvent::Text(_)
                ));
            }
            let (done, finished) = std::sync::mpsc::channel();
            let dropper = thread::spawn(move || {
                drop(stream);
                done.send(()).unwrap();
            });
            finished.recv_timeout(Duration::from_secs(2)).unwrap();
            dropper.join().unwrap();
            peer.commands.send(Action::Close).unwrap();
            assert!(peer.closed.take().unwrap().blocking_recv().unwrap());
        }
    }

    #[test]
    fn blocking_deadline_expires_during_network_wait_and_between_next_calls() {
        for paused in [false, true] {
            let mut peer = Peer::new();
            let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
                .base_url(&peer.url)
                .api_key("token")
                .build()
                .unwrap();
            let mut stream = client
                .assistant()
                .stream_with_options(
                    "q",
                    AssistantOptions::default().total_timeout(Duration::from_millis(30)),
                )
                .unwrap();
            if paused {
                thread::park_timeout(Duration::from_millis(50));
            }
            let (done, finished) = std::sync::mpsc::channel();
            let reader = thread::spawn(move || {
                let result = stream.next().unwrap().unwrap_err();
                assert!(stream.next().is_none());
                done.send(result).unwrap();
            });
            assert!(matches!(
                finished
                    .recv_timeout(Duration::from_secs(1))
                    .expect("total deadline must expire before the 300-second read timeout")
                    .error,
                Error::Timeout
            ));
            reader.join().unwrap();
            peer.commands.send(Action::Close).unwrap();
            assert!(peer.closed.take().unwrap().blocking_recv().unwrap());
        }
    }

    #[test]
    fn ordinary_http_call_completes_while_blocking_iterator_waits_on_network() {
        let mut peer = Peer::new();
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .build()
            .unwrap();
        let mut stream = client.assistant().stream("q").unwrap();
        let pending = thread::spawn(move || (stream.next(), stream));
        let acceptor = peer.listener.try_clone().unwrap();
        let responder = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(2);
            let mut socket = loop {
                match acceptor.accept() {
                    Ok((socket, _)) => break socket,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        assert!(Instant::now() < deadline);
                        thread::park_timeout(Duration::from_millis(2));
                    }
                    Err(error) => panic!("{error}"),
                }
            };
            socket.set_nonblocking(false).unwrap();
            socket
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            assert_eq!(read_request(&mut socket).line, "GET /v1/whoami HTTP/1.1");
            socket
                .write_all(response(200, r#"{"ok":true}"#, "").as_bytes())
                .unwrap();
        });
        let other = client.clone();
        let value: Value = other
            .request_json(clickhouse_loom::RouteRequest::get("/v1/whoami"))
            .unwrap();
        assert_eq!(value, json!({"ok": true}));
        assert!(!pending.is_finished());
        responder.join().unwrap();
        peer.send(delta("first"));
        let (event, stream) = pending.join().unwrap();
        assert!(matches!(event.unwrap().unwrap(), AssistantEvent::Text(_)));
        drop(stream);
        peer.commands.send(Action::Close).unwrap();
        assert!(peer.closed.take().unwrap().blocking_recv().unwrap());
    }

    #[test]
    fn blocking_stream_is_realtime_and_owns_the_last_worker() {
        let mut peer = Peer::new();
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .build()
            .unwrap();
        let mut stream = client.assistant().stream("q").unwrap();
        drop(client);
        peer.send(delta("first"));
        assert_eq!(
            stream.next().unwrap().unwrap(),
            AssistantEvent::Text("first".into())
        );
        peer.send("data: [DONE]\n\n");
        assert!(matches!(
            stream.next().unwrap().unwrap(),
            AssistantEvent::Answer(_)
        ));
        assert!(stream.next().is_none());
        drop(stream);
        peer.commands.send(Action::Close).unwrap();
        assert!(peer.closed.take().unwrap().blocking_recv().unwrap());
    }

    #[test]
    fn blocking_stream_drop_keeps_other_clone_usable() {
        let mut peer = Peer::new();
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .build()
            .unwrap();
        let stream = client.assistant().stream("q").unwrap();
        let clone = client.clone();
        drop(client);
        drop(stream);
        peer.commands.send(Action::Close).unwrap();
        assert!(peer.closed.take().unwrap().blocking_recv().unwrap());
        // A validation result proves the clone's worker remains alive.
        assert!(matches!(
            clone.assistant().ask(" ").unwrap_err().error,
            Error::Input(_)
        ));
    }

    #[test]
    fn blocking_stream_rejects_runtime_next_and_drop_is_allowed_inside_runtime() {
        let mut peer = Peer::new();
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .build()
            .unwrap();
        let mut stream = client.assistant().stream("q").unwrap();
        let runtime = tokio::runtime::Runtime::new().unwrap();
        runtime.block_on(async {
            assert!(matches!(
                client.assistant().stream("q"),
                Err(CallFailure {
                    error: Error::Configuration(_),
                    ..
                })
            ));
            assert!(matches!(
                stream.next().unwrap().unwrap_err().error,
                Error::Configuration(_)
            ));
            drop(stream);
            drop(client);
        });
        peer.commands.send(Action::Close).unwrap();
        assert!(peer.closed.take().unwrap().blocking_recv().unwrap());
    }

    #[test]
    fn blocking_ask_and_concurrent_calls_share_worker_without_blocking_runtime() {
        let server = Server::new(vec![sse(&format!("{}data: [DONE]\n\n", delta("ok")))]);
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("token")
            .build()
            .unwrap();
        assert_eq!(client.assistant().ask("q").unwrap().text, "ok");

        let peer = Peer::new();
        let client = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
            .base_url(&peer.url)
            .api_key("token")
            .build()
            .unwrap();
        let mut stream = client.assistant().stream("q").unwrap();
        let clone = client.clone();
        let pending = thread::spawn(move || stream.next().unwrap());
        assert!(matches!(
            clone.assistant().ask(" ").unwrap_err().error,
            Error::Input(_)
        ));
        peer.send("data: [DONE]\n\n");
        assert!(pending.join().unwrap().is_err());
    }
}
