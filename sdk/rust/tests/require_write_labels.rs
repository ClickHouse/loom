//! A client built with `require_write_labels` sends an operation that stores content only
//! once `ops.capabilities` reads `write_labels` `enforced`; until then it fails with the
//! not-applied error and sends nothing. `enforced` is kept for the client's life, `pending`
//! for `WRITE_LABELS_PENDING_FOR`.

use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    sync::{Arc, Mutex},
    thread,
};

use clickhouse_loom::{
    CallOptions, Client, Error, ErrorCategory, OpsCapabilitiesOutputWriteLabels,
    WRITE_LABELS_PENDING_FOR,
};
use serde_json::{json, Value};

/// A fake Loom answering `ops.capabilities` with `write_labels` (`None`: no such key) and
/// every other operation with a stored memory, keeping each request's operation.
struct Server {
    url: String,
    write_labels: Arc<Mutex<Option<String>>>,
    seen: Arc<Mutex<Vec<String>>>,
}

impl Server {
    fn new(write_labels: Option<&str>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let labels = Arc::new(Mutex::new(write_labels.map(str::to_owned)));
        let seen = Arc::new(Mutex::new(Vec::new()));
        let (answering, recording) = (labels.clone(), seen.clone());
        thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut reader = BufReader::new(&mut stream);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                let mut len = 0;
                loop {
                    let mut header = String::new();
                    reader.read_line(&mut header).unwrap();
                    if header == "\r\n" {
                        break;
                    }
                    if let Some((name, value)) = header.split_once(':') {
                        if name.eq_ignore_ascii_case("content-length") {
                            len = value.trim().parse().unwrap();
                        }
                    }
                }
                reader.read_exact(&mut vec![0; len]).unwrap();
                let op = line.split(' ').nth(1).unwrap().trim_start_matches("/v1/");
                recording.lock().unwrap().push(op.to_owned());
                let body = if op == "ops.capabilities" {
                    let mut caps = json!({"ops": []});
                    if let Some(labels) = answering.lock().unwrap().clone() {
                        caps["write_labels"] = json!(labels);
                    }
                    caps
                } else {
                    json!({"memory_key": "k", "memory_id": "m", "version": 1})
                };
                let body = body.to_string();
                let answer = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                stream.write_all(answer.as_bytes()).unwrap();
            }
        });
        Self {
            url,
            write_labels: labels,
            seen,
        }
    }

    fn client(&self, require: bool) -> Client {
        Client::builder("acme", "team", "bot")
            .base_url(&self.url)
            .api_key("k")
            .pacing(false)
            .require_write_labels(require)
            .build()
            .unwrap()
    }

    fn seen(&self) -> Vec<String> {
        self.seen.lock().unwrap().clone()
    }
}

async fn set(client: &Client) -> Result<Value, Error> {
    client
        .call::<Value>(
            "memory.set",
            &json!({"memory_key": "k", "value": "v"}),
            CallOptions::default(),
        )
        .await
        .map(|result| result.data)
        .map_err(|failure| failure.error)
}

#[tokio::test]
async fn a_write_is_refused_unsent_while_labels_are_not_enforced() {
    for answer in [Some("pending"), None, Some("unknown")] {
        let server = Server::new(answer);
        let error = set(&server.client(true)).await.unwrap_err();
        let Error::NotApplied {
            op, fields, stored, ..
        } = &error
        else {
            panic!("{answer:?}: want NotApplied, got {error:?}");
        };
        assert_eq!(
            (op.as_str(), fields.as_slice(), *stored),
            ("memory.set", &["write_labels".to_owned()][..], false)
        );
        assert_eq!(error.category(), ErrorCategory::Dependency);
        assert!(error.retryable());
        assert_eq!(
            error.to_string(),
            "memory.set: this server stores writes unlabelled until every replica runs the label release"
        );
        assert_eq!(server.seen(), ["ops.capabilities"], "{answer:?}");
    }
}

#[tokio::test]
async fn an_enforced_server_is_sent_every_write_after_one_read() {
    let server = Server::new(Some("enforced"));
    let client = server.client(true);
    for _ in 0..2 {
        set(&client).await.unwrap();
    }
    // A clone shares the reading.
    set(&client.clone()).await.unwrap();
    assert_eq!(
        server.seen(),
        ["ops.capabilities", "memory.set", "memory.set", "memory.set"]
    );
    let caps = client.permissions(std::time::Duration::ZERO).await.unwrap();
    assert_eq!(
        caps.write_labels,
        OpsCapabilitiesOutputWriteLabels::Enforced
    );
}

#[tokio::test]
async fn a_pending_answer_is_read_again_once_it_lapses() {
    let server = Server::new(Some("pending"));
    let client = server.client(true);
    for _ in 0..2 {
        assert!(matches!(set(&client).await, Err(Error::NotApplied { .. })));
    }
    // Paused only to move the clock: the requests need real time to be answered.
    tokio::time::pause();
    tokio::time::advance(WRITE_LABELS_PENDING_FOR).await;
    tokio::time::resume();
    *server.write_labels.lock().unwrap() = Some("enforced".into());
    set(&client).await.unwrap();
    assert_eq!(
        server.seen(),
        ["ops.capabilities", "ops.capabilities", "memory.set"]
    );
}

#[tokio::test]
async fn no_capabilities_read_without_the_option_or_for_an_op_that_stores_none() {
    let server = Server::new(Some("pending"));
    set(&server.client(false)).await.unwrap();
    server
        .client(true)
        .call::<Value>(
            "memory.get",
            &json!({"memory_key": "k"}),
            CallOptions::default(),
        )
        .await
        .unwrap();
    assert_eq!(server.seen(), ["memory.set", "memory.get"]);
}
