//! The SDKs that map refusal reasons pick an error's class by its reason first, then its
//! code, then its HTTP status, held to `sdk/testdata/refusal_vectors.json`: each vector's
//! answer is served to a call and the error's kind, reason and carried value are read. A
//! `delegation_required` 401 is sent once and asks the provider for no fresh token. The
//! Python, TypeScript, Ruby and Go SDKs read the same file.

use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    thread,
};

use clickhouse_loom::{
    ApiError, CallOptions, Client, CredentialFuture, CredentialProvider, Error, ErrorKind,
    RetryPolicy, RouteRequest,
};
use serde_json::{json, Value};

const VECTORS: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../testdata/refusal_vectors.json"
);

/// A server that answers every request with one status and body, keeping each request's
/// `Authorization` header.
struct Server {
    url: String,
    seen: Arc<Mutex<Vec<String>>>,
}

impl Server {
    fn new(status: u16, body: &Value) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let recording = seen.clone();
        let body = body.to_string();
        thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut reader = BufReader::new(&mut stream);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                let (mut len, mut auth) = (0, String::new());
                loop {
                    let mut header = String::new();
                    reader.read_line(&mut header).unwrap();
                    if header == "\r\n" {
                        break;
                    }
                    if let Some((name, value)) = header.split_once(':') {
                        if name.eq_ignore_ascii_case("content-length") {
                            len = value.trim().parse().unwrap();
                        } else if name.eq_ignore_ascii_case("authorization") {
                            auth = value.trim().to_owned();
                        }
                    }
                }
                reader.read_exact(&mut vec![0; len]).unwrap();
                recording.lock().unwrap().push(auth);
                let answer = format!(
                    "HTTP/1.1 {status} Refused\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                stream.write_all(answer.as_bytes()).unwrap();
            }
        });
        Self { url, seen }
    }

    fn seen(&self) -> Vec<String> {
        self.seen.lock().unwrap().clone()
    }
}

/// A provider that counts each ask, each fresh token and each token it is told was refused.
#[derive(Default)]
struct Counting {
    asked: AtomicUsize,
    refreshed: AtomicUsize,
    invalidated: AtomicUsize,
}

impl CredentialProvider for Counting {
    fn token(&self) -> CredentialFuture<'_> {
        let n = self.asked.fetch_add(1, Ordering::SeqCst) + 1;
        Box::pin(async move { Ok(format!("t{n}")) })
    }
    fn invalidate(&self, _rejected: &str) {
        self.invalidated.fetch_add(1, Ordering::SeqCst);
    }
    fn refresh<'a>(&'a self, _rejected: &'a str) -> CredentialFuture<'a> {
        self.refreshed.fetch_add(1, Ordering::SeqCst);
        self.token()
    }
}

fn vectors(kind: &str) -> Vec<Value> {
    let raw = std::fs::read_to_string(VECTORS).unwrap_or_else(|error| panic!("{VECTORS}: {error}"));
    let file: Value = serde_json::from_str(&raw).expect("the vector file");
    assert!(!file["description"].as_str().unwrap().is_empty());
    file["vectors"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|v| v["kind"] == kind)
        .cloned()
        .collect()
}

fn client(server: &Server, provider: Option<Arc<Counting>>) -> Client {
    let builder = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .retry(RetryPolicy::disabled());
    let builder = match provider {
        Some(provider) => builder.credential_provider(provider),
        None => builder.api_key("k"),
    };
    builder.build().unwrap()
}

async fn refused(client: &Client) -> ApiError {
    let failure = client
        .call::<Value>(
            "memory.set",
            &json!({"memory_key": "k", "value": "v"}),
            CallOptions::default(),
        )
        .await
        .unwrap_err();
    match failure.error {
        Error::Api(error) => *error,
        other => panic!("not an API error: {other}"),
    }
}

/// The kind a code answers when its reason has no kind of its own.
fn code_kind(status: u64, code: &str) -> ErrorKind {
    match (status, code) {
        (500.., _) => ErrorKind::BackendUnavailable,
        (_, "AUTH_INVALID" | "AUTH_INSUFFICIENT") => ErrorKind::Auth,
        (_, "PRECONDITION_FAILED") => ErrorKind::PreconditionFailed,
        _ => ErrorKind::Validation,
    }
}

#[tokio::test]
async fn each_answer_raises_its_kind() {
    let http = vectors("http");
    assert!(!http.is_empty());
    for vector in http {
        let name = vector["name"].as_str().unwrap();
        let want = &vector["expect"];
        let status = vector["status"].as_u64().unwrap();
        let server = Server::new(status as u16, &vector["body"]);
        let error = refused(&client(&server, None)).await;
        let kind = match want["class"].as_str().unwrap() {
            "" => code_kind(status, want["code"].as_str().unwrap()),
            "DelegationRequired" => ErrorKind::DelegationRequired,
            "LabelRefused" => ErrorKind::LabelRefused,
            other => panic!("{name}: no kind for {other}"),
        };
        assert_eq!(error.kind(), kind, "{name}");
        assert_eq!(error.reason(), want["reason"].as_str(), "{name}");
        assert_eq!(error.code, want["code"].as_str().unwrap(), "{name}");
        assert_eq!(u64::from(error.status), status, "{name}");
        let link = want["consent_link"].as_str().unwrap();
        assert_eq!(error.consent_link().unwrap_or(""), link, "{name}");
        let namespaces: Vec<&str> = want["namespaces"]
            .as_array()
            .unwrap()
            .iter()
            .map(|n| n.as_str().unwrap())
            .collect();
        assert_eq!(error.namespaces(), namespaces, "{name}");
        if !link.is_empty() {
            assert!(!error.to_string().contains(link), "{name}");
        }
    }
}

#[tokio::test]
async fn a_terminal_401_is_sent_once_and_asks_for_no_fresh_token() {
    let vector = vectors("http")
        .into_iter()
        .find(|v| v["expect"]["terminal"] == true)
        .unwrap();
    let status = vector["status"].as_u64().unwrap() as u16;
    let link = vector["expect"]["consent_link"]
        .as_str()
        .unwrap()
        .to_owned();

    let server = Server::new(status, &vector["body"]);
    let provider = Arc::new(Counting::default());
    let error = refused(&client(&server, Some(provider.clone()))).await;
    assert_eq!(error.kind(), ErrorKind::DelegationRequired);
    assert!(error.kind().is_auth());
    assert_eq!(error.consent_link(), Some(link.as_str()));
    assert_eq!(server.seen(), ["Bearer t1"]);
    assert_eq!(provider.refreshed.load(Ordering::SeqCst), 0);
    assert_eq!(provider.invalidated.load(Ordering::SeqCst), 0);

    let server = Server::new(status, &vector["body"]);
    let provider = Arc::new(Counting::default());
    let routed = client(&server, Some(provider.clone()))
        .request_json::<Value>(RouteRequest::post("/mcp").json(&json!({})))
        .await
        .unwrap_err();
    let routed = match routed {
        Error::Api(error) => error,
        other => panic!("not an API error: {other}"),
    };
    assert_eq!(routed.kind(), ErrorKind::DelegationRequired);
    assert!(!routed.to_string().contains(&link));
    assert_eq!(server.seen(), ["Bearer t1"]);
    assert_eq!(provider.refreshed.load(Ordering::SeqCst), 0);
    assert_eq!(provider.invalidated.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn a_terminal_401_is_not_resent_by_a_policy_that_lists_401() {
    let vector = vectors("http")
        .into_iter()
        .find(|v| v["expect"]["terminal"] == true)
        .unwrap();
    let server = Server::new(vector["status"].as_u64().unwrap() as u16, &vector["body"]);
    let mut retry = RetryPolicy::disabled();
    retry.max_attempts = 3;
    retry.backoff = std::time::Duration::ZERO;
    retry.statuses = [401].into();
    let client = Client::builder("org", "ns", "bot")
        .base_url(&server.url)
        .retry(retry)
        .api_key("k")
        .build()
        .unwrap();
    assert_eq!(refused(&client).await.kind(), ErrorKind::DelegationRequired);
    assert_eq!(server.seen(), ["Bearer k"]);
}
