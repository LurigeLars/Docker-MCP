//! Tool schemas in the shape FastMCP publishes for server.py: no `$schema`, `$defs` or `format`,
//! nullable types as `anyOf`, `additionalProperties: false`, and output schemas per return type.

use serde_json::{Map, Value, json};

/// Tools that return a list of rows.
const LIST_TOOLS: [&str; 3] = ["compose_status", "containers_list", "images_list"];
/// Tools that return one object.
const DICT_TOOLS: [&str; 8] = [
    "container_inspect", "container_logs", "container_restart", "container_stats", "image_inspect",
    "image_prune_dangling", "image_pull", "tool_usage",
];

pub fn output_schema(tool: &str) -> Option<Value> {
    if LIST_TOOLS.contains(&tool) {
        Some(json!({"properties": {"result": {"items": {"additionalProperties": true, "type": "object"}, "type": "array"}},
                    "required": ["result"], "type": "object", "x-fastmcp-wrap-result": true}))
    } else if DICT_TOOLS.contains(&tool) {
        Some(json!({"additionalProperties": true, "type": "object"}))
    } else if tool.starts_with("scout_") {
        Some(json!({"properties": {"result": {"type": "string"}}, "required": ["result"], "type": "object",
                    "x-fastmcp-wrap-result": true}))
    } else {
        None
    }
}

/// schemars output to the FastMCP/pydantic form of the same schema.
pub fn input_schema(schema: Value) -> Value {
    let defs = schema.get("$defs").cloned().unwrap_or(Value::Null);
    let mut out = normalize(schema, &defs);
    if let Some(m) = out.as_object_mut() {
        m.remove("$schema");
        m.remove("$defs");
        m.entry("properties").or_insert(json!({}));
        m.insert("additionalProperties".into(), json!(false));
    }
    out
}

fn normalize(value: Value, defs: &Value) -> Value {
    match value {
        Value::Object(mut map) => {
            if let Some(Value::String(reference)) = map.get("$ref") {
                let name = reference.rsplit('/').next().unwrap_or_default();
                if let Some(target) = defs.get(name).cloned() {
                    map.remove("$ref");
                    // Keys beside the reference (default, description) win over the definition.
                    if let Value::Object(target) = target {
                        for (k, v) in target {
                            map.entry(k).or_insert(v);
                        }
                    }
                }
            }
            map.remove("format");
            let mut out: Map<String, Value> = map.into_iter().map(|(k, v)| (k, normalize(v, defs))).collect();
            // {"type": ["array", "null"], "items": X} -> {"anyOf": [{"type": "array", "items": X}, {"type": "null"}]}
            if let Some(Value::Array(kinds)) = out.get("type").cloned() {
                if kinds.iter().any(|k| k == "null") {
                    out.remove("type");
                    let mut variant = Map::new();
                    let meta = ["default", "description", "title"];
                    for (k, v) in std::mem::take(&mut out) {
                        if meta.contains(&k.as_str()) {
                            out.insert(k, v);
                        } else {
                            variant.insert(k, v);
                        }
                    }
                    let mut options = Vec::new();
                    for kind in kinds.into_iter().filter(|k| k != "null") {
                        let mut o = variant.clone();
                        o.insert("type".into(), kind);
                        options.push(Value::Object(o));
                    }
                    options.push(json!({"type": "null"}));
                    out.insert("anyOf".into(), Value::Array(options));
                }
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.into_iter().map(|v| normalize(v, defs)).collect()),
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_the_pydantic_form() {
        let schemars = json!({"$schema": "https://json-schema.org/draft/2020-12/schema", "$defs": {
                "Op": {"enum": ["a", "b"], "type": "string"}},
            "properties": {
                "operation": {"$ref": "#/$defs/Op", "default": "b"},
                "services": {"default": null, "items": {"type": "string"}, "type": ["array", "null"]},
                "tail": {"default": 200, "format": "int64", "type": "integer"},
                "tool": {"default": null, "maxLength": 64, "type": ["string", "null"]}},
            "required": ["operation"], "type": "object"});
        assert_eq!(input_schema(schemars), json!({
            "properties": {
                "operation": {"default": "b", "enum": ["a", "b"], "type": "string"},
                "services": {"anyOf": [{"items": {"type": "string"}, "type": "array"}, {"type": "null"}], "default": null},
                "tail": {"default": 200, "type": "integer"},
                "tool": {"anyOf": [{"maxLength": 64, "type": "string"}, {"type": "null"}], "default": null}},
            "required": ["operation"], "type": "object", "additionalProperties": false}));
        assert_eq!(input_schema(json!({"type": "object"})), json!({"type": "object", "properties": {}, "additionalProperties": false}));
    }

    #[test]
    fn output_schema_classes() {
        assert_eq!(output_schema("images_list").unwrap()["x-fastmcp-wrap-result"], json!(true));
        assert_eq!(output_schema("image_pull").unwrap(), json!({"additionalProperties": true, "type": "object"}));
        assert_eq!(output_schema("scout_sbom").unwrap()["properties"]["result"]["type"], json!("string"));
        assert!(output_schema("repo_status").is_none());
    }
}
