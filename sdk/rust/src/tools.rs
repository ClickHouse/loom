//! Model tool definitions and execution against one configured client.

use serde::{de::DeserializeOwned, Serialize};
use serde_json::{json, Map, Value};
use std::sync::LazyLock;

use crate::{CallOptions, Client, Error};

/// The shape a model provider expects for its tool definitions.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ToolFormat {
    OpenAi,
    Anthropic,
    #[default]
    Generic,
}

/// The six basic model tools, in definition order.
pub const TOOL_NAMES: [&str; 6] = [
    "loom_remember",
    "loom_recall",
    "loom_ask",
    "loom_offload",
    "loom_read_parked",
    "loom_note",
];

const INSUFFICIENT: &str =
    r#"{"insufficient":true,"metadata_omitted":true,"reason":"max_result_chars"}"#;

static SPECS: LazyLock<Vec<Value>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("tool_specs.json")).expect("embedded tool definitions")
});

/// Definitions for all six tools, without binding a client.
pub fn tool_definitions(format: ToolFormat) -> Vec<Value> {
    definitions(format, &TOOL_NAMES)
}

fn definitions(format: ToolFormat, names: &[&str]) -> Vec<Value> {
    SPECS
        .iter()
        .filter(|s| names.contains(&s["name"].as_str().unwrap()))
        .cloned()
        .map(|s| match format {
            ToolFormat::Generic => s,
            ToolFormat::Anthropic => json!({
                "name": s["name"], "description": s["description"], "input_schema": s["parameters"],
            }),
            ToolFormat::OpenAi => json!({"type": "function", "function": {
                "name": s["name"], "description": s["description"],
                "parameters": s["parameters"], "strict": false,
            }}),
        })
        .collect()
}

/// Model tools bound to the client's identity, transport and run lifecycle.
///
/// `execute` accepts a JSON object or a JSON argument string. It returns the text
/// to give the model. Unknown fields (including identity) are refused locally.
/// Results that cannot fit report insufficiency; recall drops whole hits first.
/// Receiving an answer does not declare that its citations were used or delivered.
/// Recall and ask use the configured agent, user and session as reader filters.
/// An explicit run ID filters reads and lets ask load that run's notes.
/// A RunHandle supplies ambient context without filtering reads to its run.
/// With an explicit run ID, recall's `scratchpad` includes run and session notes.
/// With a RunHandle, recall reads the run's notes separately as `run_scratchpad`.
///
/// ```no_run
/// use clickhouse_loom::{Client, Error, ToolFormat};
/// use serde_json::json;
///
/// # async fn example() -> Result<(), Error> {
/// let client = Client::builder("org", "memory", "assistant")
///     .user_id("user-1").session_id("conversation-1").build()?;
/// let tools = client.tools().only(["loom_remember", "loom_recall"])?
///     .max_result_chars(8_000)?;
/// let definitions = tools.definitions(ToolFormat::OpenAi);
/// assert!(tools.has("loom_recall"));
/// let arguments = json!({"query": "What seat does the user prefer?"});
/// let result = tools.execute("loom_recall", &arguments.to_string()).await?;
/// # let _ = (definitions, result);
/// # Ok(())
/// # }
/// ```
#[derive(Clone, Debug)]
pub struct AgentTools {
    pub(crate) client: Client,
    names: Vec<&'static str>,
    max_result_chars: usize,
}

impl Client {
    pub fn tools(&self) -> AgentTools {
        AgentTools::new(self.clone())
    }
}

impl AgentTools {
    pub fn new(client: Client) -> Self {
        Self {
            client,
            names: TOOL_NAMES.to_vec(),
            max_result_chars: 8_000,
        }
    }

    /// Offer and execute only these tools. An empty list offers none.
    pub fn only(mut self, names: impl IntoIterator<Item = impl AsRef<str>>) -> Result<Self, Error> {
        let requested: Vec<_> = names.into_iter().map(|n| n.as_ref().to_owned()).collect();
        for name in &requested {
            if !TOOL_NAMES.contains(&name.as_str()) {
                return Err(Error::Input(format!("unknown tool {name}")));
            }
        }
        self.names.retain(|n| requested.iter().any(|r| r == n));
        Ok(self)
    }

    /// Limit Unicode characters, including the omission receipt.
    pub fn max_result_chars(mut self, limit: usize) -> Result<Self, Error> {
        if limit < INSUFFICIENT.chars().count() {
            return Err(Error::Input(
                "max_result_chars is too small to report omissions".into(),
            ));
        }
        self.max_result_chars = limit;
        Ok(self)
    }

    pub fn definitions(&self, format: ToolFormat) -> Vec<Value> {
        definitions(format, &self.names)
    }

    pub fn has(&self, name: &str) -> bool {
        self.names.contains(&name)
    }

    /// Run one model call. Server and transport failures retain the SDK error type.
    pub async fn execute(&self, name: &str, args: &impl Serialize) -> Result<String, Error> {
        if !self.has(name) {
            return Err(Error::Input(format!("unknown or disabled tool {name}")));
        }
        let args = parse_args(args)?;
        let spec = SPECS
            .iter()
            .find(|s| s["name"] == name)
            .expect("enabled tool");
        let mut body = validate_args(&spec["parameters"], args)?;
        if matches!(name, "loom_recall" | "loom_ask") {
            // Reader filters are not writer identity fields in the client policy.
            for key in ["agent", "user_id", "session_id"] {
                if let Some(value) = self.client.effective_identity().get(key) {
                    body.insert(key.into(), value.clone());
                }
            }
            // An ambient run is telemetry context, not a reader filter.
            if self.client.run_context.is_none() {
                if let Some(id) = self.client.effective_identity()["run_id"]
                    .as_str()
                    .filter(|id| !id.is_empty() && *id != "-")
                {
                    body.insert("run_id".into(), json!(id));
                }
            }
        }
        let op = match name {
            "loom_remember" => {
                // A model acts on the receipt and reads no row again.
                body.insert("wait_for_verdict".into(), json!(true));
                "memory.set"
            }
            "loom_recall" => {
                body.insert("bodies".into(), json!("full"));
                body.insert("explain".into(), json!(false));
                "memory.search"
            }
            "loom_ask" => "memory.ask",
            "loom_offload" => "context.offload",
            "loom_read_parked" => "context.fetch",
            "loom_note" => "working_memory.append",
            _ => unreachable!("enabled tool"),
        };
        // Keep the run admitted across search and the working-note continuation.
        let client = self
            .client
            .admitted_client()
            .map_err(|failure| failure.error)?;
        let result: Map<String, Value> = client
            .call(op, &body, CallOptions::default())
            .await
            .map_err(|failure| failure.error)?
            .data;
        let result = Value::Object(result);
        match name {
            "loom_remember" => validate_response::<crate::MemorySetOutput>(&result)?,
            "loom_recall" => validate_response::<crate::MemorySearchOutput>(&result)?,
            "loom_ask" => validate_response::<crate::MemoryAskOutput>(&result)?,
            "loom_offload" => validate_response::<crate::ContextOffloadOutput>(&result)?,
            "loom_read_parked" => validate_response::<crate::ContextFetchOutput>(&result)?,
            "loom_note" => validate_response::<crate::WorkingMemoryMutationOutput>(&result)?,
            _ => unreachable!("enabled tool"),
        }
        let mut out = model_result(name, &body, result);
        // Search already includes the notes for a run named in its body.
        if name == "loom_recall" && client.run_context.is_some() {
            let notes = client
                .working_memory_render(
                    crate::WorkingMemoryRenderInput::new()
                        .format(crate::WorkingMemoryRenderInputFormat::Markdown),
                )
                .await?;
            out["run_scratchpad"] = json!(notes.rendered);
            out["run_scratchpad_blocks"] = json!(notes.block_count);
        }
        Ok(fit_result(out, self.max_result_chars))
    }
}

fn validate_response<T: DeserializeOwned>(value: &Value) -> Result<(), Error> {
    T::deserialize(value)
        .map(|_| ())
        .map_err(|source| Error::Protocol {
            status: 200,
            source,
        })
}

pub(crate) fn parse_args(args: &impl Serialize) -> Result<Map<String, Value>, Error> {
    let mut value = serde_json::to_value(args).map_err(|e| Error::Input(e.to_string()))?;
    if let Value::String(text) = value {
        value = if text.trim().is_empty() {
            json!({})
        } else {
            serde_json::from_str(&text)
                .map_err(|e| Error::Input(format!("tool arguments are not valid JSON: {e}")))?
        };
    }
    match value {
        Value::Object(args) => Ok(args),
        Value::Null => Ok(Map::new()),
        _ => Err(Error::Input("tool arguments must be a JSON object".into())),
    }
}

fn validate_args(
    schema: &Value,
    mut args: Map<String, Value>,
) -> Result<Map<String, Value>, Error> {
    let properties = schema["properties"].as_object().expect("tool properties");
    for key in args.keys() {
        if !properties.contains_key(key) {
            return Err(Error::Input(format!("unknown tool argument {key}")));
        }
    }
    let required = schema["required"].as_array().expect("required arguments");
    for (key, property) in properties {
        let mandatory = required.iter().any(|v| v == key);
        let Some(value) = args.get_mut(key) else {
            if mandatory {
                return Err(Error::Input(format!("missing tool argument {key}")));
            }
            continue;
        };
        if !mandatory && (value.is_null() || *value == "") {
            args.remove(key);
            continue;
        }
        let valid = match property["type"].as_str().unwrap() {
            "string" => value
                .as_str()
                .is_some_and(|s| !mandatory || !s.trim().is_empty()),
            "array" => value
                .as_array()
                .is_some_and(|a| a.iter().all(Value::is_string)),
            "integer" => {
                *value = integer(key, value)?;
                let n = value.as_i64().expect("validated integer");
                property["minimum"].as_i64().is_none_or(|lo| n >= lo)
                    && property["maximum"].as_i64().is_none_or(|hi| n <= hi)
            }
            _ => unreachable!("tool property type"),
        };
        if !valid
            || property
                .get("enum")
                .and_then(Value::as_array)
                .is_some_and(|a| !a.contains(value))
        {
            return Err(Error::Input(format!("invalid tool argument {key}")));
        }
    }
    Ok(args)
}

fn integer(key: &str, value: &Value) -> Result<Value, Error> {
    if let Some(n) = value.as_i64() {
        return Ok(json!(n));
    }
    if let Some(n) = value.as_str().and_then(|s| s.trim().parse::<i64>().ok()) {
        return Ok(json!(n));
    }
    // Models sometimes quote whole numbers or encode them as 5.0.
    let n = match value {
        Value::String(s) => s.trim().parse::<f64>().ok(),
        Value::Number(n) => n.as_f64(),
        _ => None,
    };
    match n {
        Some(n) if n.is_finite() && n.fract() == 0.0 && n >= 0.0 && n < i64::MAX as f64 => {
            Ok(json!(n as i64))
        }
        _ => Err(Error::Input(format!(
            "tool argument {key} must be an integer"
        ))),
    }
}

const RECALL_FIELDS: &[&str] = &[
    "abstain",
    "abstain_code",
    "abstain_reason",
    "pending_extraction",
    "degraded",
    "retrieval_confidence",
    "retrieval_risk",
    "term_leg",
    "fallback_budget_exhausted",
    "namespaces_searched",
    "namespaces_skipped",
    "next_page",
    "next",
    "bodies_elided",
    "scratchpad",
    "scratchpad_blocks",
];
const HIT_FIELDS: &[&str] = &[
    "namespace",
    "memory_type",
    "version",
    "status",
    "code_state",
    "source_class",
    "source_resource_id",
    "verified",
    "use_guidance",
    "valid_at",
    "created_at",
    "below_threshold",
    "governed",
    "superseded_by",
    "superseded_at",
    "resolved_from",
    "matched_via_superseded",
    "body_truncated",
    "next",
    "source",
    "parent_memory_key",
    "derived_from",
    "event",
];

/// How far a memory holds. Kept only when set, as most memories have none of them.
const MARK_FIELDS: &[&str] = &[
    "code_changed_since",
    "upstream_changed",
    "names_replaced",
    "contradicted_by_user",
    "protected",
    "fact_scope_label",
    "fact_branch",
    "fact_scope_ended",
    "private",
];

fn select(value: &Value, fields: &[&str]) -> Map<String, Value> {
    fields
        .iter()
        .filter_map(|k| value.get(k).map(|v| ((*k).into(), v.clone())))
        .collect()
}

/// The `fields` of `value` that hold something: not null, false or empty.
fn select_filled(value: &Value, fields: &[&str]) -> Map<String, Value> {
    let mut set = select(value, fields);
    set.retain(|_, v| match v {
        Value::Null | Value::Bool(false) => false,
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        _ => true,
    });
    set
}

/// The hits of a search in the server's order, with the caller's own private notes among
/// them by similarity: each before the first hit less similar than it. A governed
/// definition keeps its place: the query names its term, whatever its similarity.
fn with_private_notes(result: &Value) -> Vec<Value> {
    let rows = |field: &str| result[field].as_array().cloned().unwrap_or_default();
    let row = |hit: &Value| (hit["namespace"].clone(), hit["memory_key"].clone());
    let rank = |hit: &Value| hit["similarity"].as_f64().unwrap_or(f64::NEG_INFINITY);
    let mut hits = rows("results");
    for mut note in rows("private_results") {
        if hits.iter().any(|hit| row(hit) == row(&note)) {
            continue;
        }
        note["private"] = json!(true);
        let at = hits
            .iter()
            .position(|hit| hit["governed"] != true && rank(hit) < rank(&note));
        hits.insert(at.unwrap_or(hits.len()), note);
    }
    hits
}

fn model_result(name: &str, body: &Map<String, Value>, mut result: Value) -> Value {
    match name {
        "loom_remember" => {
            result["stored"] = json!(
                result["memory_id"].as_str().is_some_and(|s| !s.is_empty())
                    && result["version"].as_u64().is_some_and(|v| v > 0)
                    && result["noop"] != true
                    && result["dry_run"] != true
            );
            if result["memory_key"].as_str().is_none_or(str::is_empty) {
                result["memory_key"] = body["memory_key"].clone();
            }
            result["verdict"] = result.get("conflict_verdict").cloned().unwrap_or(json!(""));
            result
        }
        "loom_recall" => {
            let mut out = select(&result, RECALL_FIELDS);
            out.extend(select_filled(&result, &["searched"]));
            let memories: Vec<_> = with_private_notes(&result)
                .iter()
                .map(|hit| {
                    let mut memory = select(hit, HIT_FIELDS);
                    memory.extend(select_filled(hit, MARK_FIELDS));
                    if hit["stage"] == "undecided" {
                        memory.extend(select(hit, &["said_by", "stage"]));
                    }
                    memory.insert("memory_key".into(), hit["memory_key"].clone());
                    memory.insert("content".into(), hit["content_excerpt"].clone());
                    let similarity = hit["similarity"].as_f64().unwrap_or_default();
                    memory.insert(
                        "similarity".into(),
                        json!((similarity * 1000.0).round() / 1000.0),
                    );
                    Value::Object(memory)
                })
                .collect();
            out.insert("memories".into(), json!(memories));
            Value::Object(out)
        }
        "loom_ask" => json!({
            "answer": result["answer"].as_str().unwrap_or_default(),
            "abstain": result["abstain"].as_bool().unwrap_or(false),
            "cited": result.get("memory_keys").filter(|v| !v.is_null()).cloned().unwrap_or(json!([])),
        }),
        "loom_offload" => json!(result["pointer"].as_str().unwrap_or_default()),
        "loom_read_parked" if result["found"] != true => json!(format!(
            "no parked text under blob_key={} (expired or never stored)",
            body["blob_key"].as_str().unwrap()
        )),
        "loom_read_parked" => json!({
            "content": result["content"].as_str().unwrap_or_default(),
            "next_offset": result.get("next_offset").cloned().unwrap_or(json!(-1)),
            "matched_lines": result["matched_lines"],
        }),
        "loom_note" => {
            json!({"noted": true, "version": result["version"], "fill_ratio": result["fill_ratio"]})
        }
        _ => unreachable!("enabled tool"),
    }
}

fn fit_result(mut out: Value, limit: usize) -> String {
    let dump = |v: &Value| {
        v.as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| v.to_string())
    };
    let mut text = dump(&out);
    let mut omitted = 0;
    while text.chars().count() > limit {
        let Some(memories) = out.get_mut("memories").and_then(Value::as_array_mut) else {
            break;
        };
        if memories.pop().is_none() {
            break;
        }
        omitted += 1;
        out["omitted"] = json!(omitted);
        text = dump(&out);
    }
    if text.chars().count() <= limit {
        text
    } else {
        INSUFFICIENT.into()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `loom_recall` answers as every Loom SDK with the tool does. The file is read at run
    /// time from the repository, and a missing or empty file fails.
    #[test]
    fn recall_answers_as_the_shared_vectors_say() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../testdata/recall_vectors.json"
        );
        let raw = std::fs::read_to_string(path).unwrap_or_else(|error| panic!("{path}: {error}"));
        let file: Value = serde_json::from_str(&raw).expect("the vector file");
        let vectors = file["vectors"].as_array().expect("vectors");
        assert!(!vectors.is_empty(), "the vector file holds no vector");
        for vector in vectors {
            let name = &vector["name"];
            let limit = vector["max_result_chars"].as_u64().expect("limit") as usize;
            let out = model_result("loom_recall", &Map::new(), vector["answer"].clone());
            let text = fit_result(out, limit);
            assert!(text.chars().count() <= limit, "{name}");
            let result: Value = serde_json::from_str(&text).expect("a JSON result");
            assert_eq!(result, vector["result"], "{name}");
        }
    }
}
