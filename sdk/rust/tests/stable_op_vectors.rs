//! The shared stable-op vectors: per op with a contract, one request per input field and
//! one answer holding every output field. Each request, beside the op's identity (the
//! identity keys its input takes), and the answer go through the op's generated request and
//! response types and back, and must come out equal: a field the types drop or rename fails.
//! The other SDKs read the same file.

use std::collections::BTreeSet;

use serde::{de::DeserializeOwned, Serialize};
use serde_json::Value;

const FILE: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../testdata/stable_op_vectors.json"
);

/// The ops this test has types for; a vector of any other op fails.
const OPS: &[&str] = &[
    "assistant.ask",
    "assistant.feedback.submit",
    "delegation.consent_link",
    "delegation.list",
    "identity.members_in",
    "insights.catalog",
    "insights.query",
    "knowledge.bulk_add",
    "knowledge.catalog",
    "knowledge.get",
    "knowledge.query",
    "live.query",
    "memory.bulk_set",
    "memory.set",
    "search.query",
    "stewardship.get",
    "working_memory.set",
];

fn round_trip<T: DeserializeOwned + Serialize>(value: &Value, what: &str) {
    let typed: T =
        serde_json::from_value(value.clone()).unwrap_or_else(|error| panic!("{what}: {error}"));
    let back = serde_json::to_value(typed).unwrap_or_else(|error| panic!("{what}: {error}"));
    assert_eq!(&back, value, "{what}");
}

/// Round-trips each request through `T`, under the name it fails with.
fn each<T: DeserializeOwned + Serialize>(requests: &[(String, Value)]) {
    for (what, request) in requests {
        round_trip::<T>(request, what);
    }
}

fn check(op: &str, requests: &[(String, Value)], response: &Value) {
    use clickhouse_loom as loom;
    let answer = format!("{op} answer");
    match op {
        "assistant.ask" => {
            each::<loom::AssistantAskInput>(requests);
            round_trip::<loom::AssistantAskOutput>(response, &answer);
        }
        "assistant.feedback.submit" => {
            each::<loom::AssistantFeedbackSubmitInput>(requests);
            round_trip::<loom::AssistantFeedbackSubmitOutput>(response, &answer);
        }
        "delegation.consent_link" => {
            each::<loom::DelegationConsentLinkInput>(requests);
            round_trip::<loom::DelegationConsentLinkOutput>(response, &answer);
        }
        "delegation.list" => {
            each::<loom::DelegationListInput>(requests);
            round_trip::<loom::DelegationListOutput>(response, &answer);
        }
        "identity.members_in" => {
            each::<loom::IdentityMembersInInput>(requests);
            round_trip::<loom::IdentityMembersInOutput>(response, &answer);
        }
        "insights.catalog" => {
            each::<loom::InsightsCatalogInput>(requests);
            round_trip::<loom::InsightsCatalogOutput>(response, &answer);
        }
        "insights.query" => {
            each::<loom::InsightsQueryInput>(requests);
            round_trip::<loom::InsightsQueryOutput>(response, &answer);
        }
        "knowledge.bulk_add" => {
            each::<loom::KnowledgeBulkAddInput>(requests);
            round_trip::<loom::KnowledgeBulkAddOutput>(response, &answer);
        }
        "knowledge.catalog" => {
            each::<loom::KnowledgeCatalogInput>(requests);
            round_trip::<loom::KnowledgeCatalogOutput>(response, &answer);
        }
        "knowledge.get" => {
            each::<loom::KnowledgeGetInput>(requests);
            round_trip::<loom::KnowledgeGetOutput>(response, &answer);
        }
        "knowledge.query" => {
            each::<loom::KnowledgeQueryInput>(requests);
            round_trip::<loom::KnowledgeQueryOutput>(response, &answer);
        }
        "live.query" => {
            each::<loom::LiveQueryInput>(requests);
            round_trip::<loom::LiveQueryOutput>(response, &answer);
        }
        "memory.bulk_set" => {
            each::<loom::MemoryBulkSetInput>(requests);
            round_trip::<loom::MemoryBulkSetOutput>(response, &answer);
        }
        "memory.set" => {
            each::<loom::MemorySetInput>(requests);
            round_trip::<loom::MemorySetOutput>(response, &answer);
        }
        "search.query" => {
            each::<loom::SearchInput>(requests);
            round_trip::<loom::SearchOutput>(response, &answer);
        }
        "stewardship.get" => {
            each::<loom::StewardshipGetInput>(requests);
            round_trip::<loom::StewardshipGetOutput>(response, &answer);
        }
        "working_memory.set" => {
            each::<loom::WorkingMemorySetInput>(requests);
            round_trip::<loom::WorkingMemoryMutationOutput>(response, &answer);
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
        // The identity a client sends beside the body, as far as the op takes it.
        let identity = vector["identity"].as_object().expect("identity");
        let requests: Vec<(String, Value)> = vector["requests"]
            .as_array()
            .expect("requests")
            .iter()
            .map(|request| {
                let field = request["field"].as_str().expect("field");
                let mut body = identity.clone();
                body.extend(request["body"].as_object().expect("body").clone());
                (format!("{op} {field}"), Value::Object(body))
            })
            .collect();
        check(op, &requests, &vector["response"]);
    }
}
