use super::*;

// Store notes by the request's body scope, as working_memory does. Search
// deliberately returns session notes and a memory from an earlier run.
fn note_server() -> Server {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    listener.set_nonblocking(true).unwrap();
    let (sender, requests) = mpsc::unbounded_channel();
    let stop = Arc::new(AtomicBool::new(false));
    let stopped = stop.clone();
    let worker = thread::spawn(move || {
        let mut notes = HashMap::<String, String>::new();
        while !stopped.load(Ordering::Relaxed) {
            let (mut stream, _) = match listener.accept() {
                Ok(pair) => pair,
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::park_timeout(Duration::from_millis(5));
                    continue;
                }
                Err(e) => panic!("accept: {e}"),
            };
            stream.set_nonblocking(false).unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            stream
                .set_write_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let request = read_request(&mut stream);
            let scope = [
                "org",
                "namespace",
                "agent",
                "user_id",
                "session_id",
                "run_id",
            ]
            .map(|key| request.body[key].as_str().unwrap_or("-").to_owned())
            .join("/");
            let data = if request.line.contains("/run.begin ") {
                json!({"run_id":"current","started_at":"2026-01-01T00:00:00Z"})
            } else if request.line.contains("/run.complete ") {
                json!({"run_id":"current","status":"completed","duration_ms":1})
            } else if request.line.contains("/working_memory.append ") {
                notes
                    .entry(scope)
                    .or_default()
                    .push_str(request.body["addition"].as_str().unwrap());
                note_receipt()
            } else if request.line.contains("/memory.search ") {
                json!({"results":[{"memory_key":"earlier","memory_type":"semantic","distance":0.0,"content_excerpt":"prior-run fact","similarity":1.0}],
                    "embedding_model":"test","scratchpad":"session note","scratchpad_blocks":1})
            } else {
                assert!(request.line.contains("/working_memory.render "));
                let content = notes.get(&scope).cloned().unwrap_or_default();
                render_receipt(&content)
            };
            sender.send(request).unwrap();
            stream
                .write_all(response(200, data, "").as_bytes())
                .unwrap();
        }
    });
    Server {
        url,
        requests: Mutex::new(requests),
        stop,
        worker: Some(worker),
    }
}

pub(super) fn render_receipt(content: &str) -> Value {
    json!({"rendered":content,"blocks":[],"block_count":usize::from(!content.is_empty()),
        "total_chars":content.chars().count()})
}

async fn assert_requests(server: &Server) {
    let note = server.request().await;
    let search = server.request().await;
    let render = server.request().await;
    assert!(search.line.contains("/memory.search "));
    assert!(search.body.get("run_id").is_none());
    assert!(render.line.contains("/working_memory.render "));
    assert_eq!(render.body["format"], "markdown");
    for key in [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "run_id",
    ] {
        assert_eq!(render.body[key], note.body[key], "{key}");
    }
    assert_eq!(render.body["run_id"], "current");
}

fn assert_recall(text: &str) {
    let out: Value = serde_json::from_str(text).unwrap();
    assert_eq!(out["run_scratchpad"], "本轮计划");
    assert_eq!(out["run_scratchpad_blocks"], 1);
    assert_eq!(out["scratchpad"], "session note");
    assert_eq!(out["memories"][0]["content"], "prior-run fact");
}

#[tokio::test]
async fn recall_reads_written_run_notes_without_losing_prior_memories() {
    let server = note_server();
    let tools = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .user_id("user")
        .session_id("session")
        .run_id("current")
        .build()
        .unwrap()
        .tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .await
        .unwrap();
    assert_recall(
        &tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap(),
    );
    assert_requests(&server).await;
}

#[tokio::test]
async fn run_handle_recall_reads_written_notes() {
    let server = note_server();
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let tools = run.client().tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .await
        .unwrap();
    assert_recall(
        &tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap(),
    );
    assert_requests(&server).await;
    run.complete("done").await.unwrap();
    server.request().await;
    assert!(tools
        .execute("loom_recall", &json!({"query":"q"}))
        .await
        .is_err());
    assert!(server.requests.lock().await.try_recv().is_err());
}

#[tokio::test]
async fn recall_keeps_run_admission_until_notes_arrive() {
    let (server, release) = Server::with_response_gate(
        vec![
            response(
                200,
                json!({"run_id":"current","started_at":"2026-01-01T00:00:00Z"}),
                "",
            ),
            response(200, json!({"results":[],"embedding_model":"test"}), ""),
            response(200, render_receipt("note"), ""),
            response(
                200,
                json!({"run_id":"current","status":"completed","duration_ms":1}),
                "",
            ),
        ],
        2,
    );
    let mut run = server.client().start_run("task").await.unwrap();
    server.request().await;
    let tools = run.client().tools();
    let pending =
        tokio::spawn(async move { tools.execute("loom_recall", &json!({"query":"q"})).await });
    server.request().await;
    assert!(server
        .request()
        .await
        .line
        .contains("/working_memory.render "));
    assert!(run.complete("too early").await.is_err());
    release.send(()).unwrap();
    let out: Value = serde_json::from_str(&pending.await.unwrap().unwrap()).unwrap();
    assert_eq!(out["run_scratchpad"], "note");
    run.complete("done").await.unwrap();
    server.request().await;
}

#[cfg(feature = "blocking")]
#[test]
fn blocking_recall_reads_written_run_notes() {
    let server = note_server();
    let tools = clickhouse_loom::blocking::Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .api_key("")
        .user_id("user")
        .session_id("session")
        .run_id("current")
        .build()
        .unwrap()
        .tools();
    tools
        .execute("loom_note", &json!({"addition":"本轮计划"}))
        .unwrap();
    assert_recall(&tools.execute("loom_recall", &json!({"query":"q"})).unwrap());
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(assert_requests(&server));
}

#[tokio::test]
async fn run_notes_obey_the_result_budget_and_preserve_empty_receipts() {
    for content in ["".to_owned(), "计划".repeat(1000)] {
        let server = Server::new(vec![
            response(200, json!({"results":[],"embedding_model":"test"}), ""),
            response(200, render_receipt(&content), ""),
        ]);
        let tools = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .run_id("current")
            .build()
            .unwrap()
            .tools()
            .max_result_chars(300)
            .unwrap();
        let text = tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap();
        assert!(text.chars().count() <= 300);
        let out: Value = serde_json::from_str(&text).unwrap();
        if content.is_empty() {
            assert_eq!(out["run_scratchpad"], "");
            assert_eq!(out["run_scratchpad_blocks"], 0);
        } else {
            assert_eq!(out["insufficient"], true);
            assert_eq!(out["metadata_omitted"], true);
        }
        server.request().await;
        server.request().await;
    }
}

#[tokio::test]
async fn run_note_read_failures_are_not_silently_omitted() {
    for (status, data) in [
        (200, json!({"rendered":false})),
        (403, json!({"detail":"denied"})),
    ] {
        let server = Server::new(vec![
            response(200, json!({"results":[],"embedding_model":"test"}), ""),
            response(status, data, ""),
        ]);
        let tools = Client::builder("org", "ns", "bot")
            .base_url(&server.url)
            .api_key("")
            .run_id("current")
            .build()
            .unwrap()
            .tools();
        let error = tools
            .execute("loom_recall", &json!({"query":"q"}))
            .await
            .unwrap_err();
        if status == 200 {
            assert!(matches!(error, Error::Protocol { .. }));
        } else {
            assert!(matches!(error, Error::Api(api) if api.status == 403));
        }
        server.request().await;
        server.request().await;
        assert!(server.requests.lock().await.try_recv().is_err());
    }
}
