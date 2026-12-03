// A replica on the previous build answers `code.calibrate` without the two fields this
// build added. The reply must keep them absent: an older build did not say "unknown";
// it never had the keys. An explicit null is the new build's unknown and must survive.
use clickhouse_loom::CodeCalibrateOutput;
use serde_json::{json, Value};

const PREVIOUS_BUILD_REPLY: &str = include_str!("fixtures/code_calibrate_previous.json");

#[test]
fn a_previous_builds_reply_keeps_the_new_fields_absent() {
    let decoded: CodeCalibrateOutput = serde_json::from_str(PREVIOUS_BUILD_REPLY).unwrap();
    assert_eq!(decoded.noise_floor, 0.41);
    assert_eq!(decoded.embedder_model, "bge-m3");
    let encoded = serde_json::to_value(&decoded).unwrap();
    assert!(
        encoded.get("probe_source").is_none(),
        "probe_source must stay absent, not become null"
    );
    assert!(
        encoded.get("strata").is_none(),
        "strata must stay absent, not become null"
    );
}

#[test]
fn an_explicit_null_is_not_absence() {
    let mut reply: Value = json!({
        "noise_floor": 0.41,
        "abstain_threshold": 0.46,
        "rerank_skip_above": 0.72,
        "embedder_model": "bge-m3",
        "positives": 120,
        "distractors": 120,
        "probe_source": null,
        "strata": null
    });
    let decoded: CodeCalibrateOutput = serde_json::from_value(reply.take()).unwrap();
    let encoded = serde_json::to_value(&decoded).unwrap();
    assert_eq!(encoded["probe_source"], Value::Null);
    assert_eq!(encoded["strata"], Value::Null);
}
