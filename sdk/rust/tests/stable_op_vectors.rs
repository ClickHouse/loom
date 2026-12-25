//! The shared stable-op vectors: per op with a contract, one request per input field and
//! one answer holding every output field. Each request, beside the client's identity, and
//! the answer go through the op's generated request and response types and back, and must
//! come out equal: a field the types drop or rename fails. The other SDKs read the same file.

use std::collections::BTreeSet;

use serde::{de::DeserializeOwned, Serialize};
use serde_json::{Map, Value};

const FILE: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../testdata/stable_op_vectors.json"
);

/// The ops this test has types for; a vector of any other op fails.
const OPS: &[&str] = &[
    "insights.catalog",
    "insights.query",
    "knowledge.get",
    "knowledge.query",
    "search.query",
    "stewardship.get",
];

fn round_trip<T: DeserializeOwned + Serialize>(value: &Value, what: &str) {
    let typed: T =
        serde_json::from_value(value.clone()).unwrap_or_else(|error| panic!("{what}: {error}"));
    let back = serde_json::to_value(typed).unwrap_or_else(|error| panic!("{what}: {error}"));
    assert_eq!(&back, value, "{what}");
}

fn check(op: &str, request: &Value, response: &Value, what: &str) {
    use clickhouse_loom as loom;
    let answer = format!("{op} answer");
    match op {
        "insights.catalog" => {
            round_trip::<loom::InsightsCatalogInput>(request, what);
            round_trip::<loom::InsightsCatalogOutput>(response, &answer);
        }
        "insights.query" => {
            round_trip::<loom::InsightsQueryInput>(request, what);
            round_trip::<loom::InsightsQueryOutput>(response, &answer);
        }
        "knowledge.get" => {
            round_trip::<loom::KnowledgeGetInput>(request, what);
            round_trip::<loom::KnowledgeGetOutput>(response, &answer);
        }
        "knowledge.query" => {
            round_trip::<loom::KnowledgeQueryInput>(request, what);
            round_trip::<loom::KnowledgeQueryOutput>(response, &answer);
        }
        "search.query" => {
            round_trip::<loom::SearchInput>(request, what);
            round_trip::<loom::SearchOutput>(response, &answer);
        }
        "stewardship.get" => {
            round_trip::<loom::StewardshipGetInput>(request, what);
            round_trip::<loom::StewardshipGetOutput>(response, &answer);
        }
        other => panic!("{other}: no typed round trip for this op; add it to OPS and here"),
    }
}

#[test]
fn each_request_and_answer_keeps_every_field() {
    let raw = std::fs::read_to_string(FILE).unwrap_or_else(|error| panic!("{FILE}: {error}"));
    let file: Value = serde_json::from_str(&raw).expect("the vector file");
    let vectors = file["ops"].as_array().expect("ops");
    let ops: BTreeSet<&str> = vectors
        .iter()
        .map(|vector| vector["op"].as_str().expect("op"))
        .collect();
    assert_eq!(ops, OPS.iter().copied().collect::<BTreeSet<_>>());
    for vector in vectors {
        let op = vector["op"].as_str().expect("op");
        for request in vector["requests"].as_array().expect("requests") {
            let field = request["field"].as_str().expect("field");
            // The identity every client sends beside the body.
            let mut body: Map<String, Value> = [("org", "acme"), ("namespace", "team")]
                .into_iter()
                .map(|(key, value)| (key.to_owned(), Value::from(value)))
                .collect();
            body.extend(request["body"].as_object().expect("body").clone());
            check(
                op,
                &Value::Object(body),
                &vector["response"],
                &format!("{op} {field}"),
            );
        }
    }
}
