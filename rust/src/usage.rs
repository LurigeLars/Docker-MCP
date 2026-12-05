//! Metadata-only per-tool usage statistics, same SQLite schema, buckets, codes, retention
//! and report as tool_usage.py, so existing history stays readable.

use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    path::PathBuf,
    sync::{LazyLock, Mutex},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use regex::Regex;
use rmcp::{ErrorData, model::{CallToolResponse, ErrorCode}};
use rusqlite::{Connection, params};
use serde_json::{Map, Value, json};

const BUCKETS: [i64; 21] = [
    10, 25, 50, 100, 200, 300, 500, 750, 1000, 1500, 2000, 3000, 5000, 10000, 20000, 30000, 60000, 120000, 300000,
    600000, 86400000,
];
const CODES: [&str; 9] = [
    "OK", "AUTH", "TIMEOUT", "RATE_LIMIT", "VALIDATION", "UPSTREAM", "CANCELLED", "UNCLASSIFIED_ERROR", "HANDLER_EXCEPTION",
];
const RETENTION_DAYS: i64 = 30;
static NAME: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[a-z][a-z0-9_]{0,63}$").unwrap());

type Key = (String, String, usize, &'static str);

struct State {
    pending: BTreeMap<Key, [i64; 3]>,
    count: i64,
    last_flush: Instant,
    recording_errors: i64,
    dropped_calls: i64,
}

pub struct Store {
    path: PathBuf,
    tools: BTreeSet<String>,
    enabled: bool,
    state: Mutex<State>,
}

/// Days since the epoch to (year, month, day), proleptic Gregorian.
fn civil(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (yoe + era * 400 + i64::from(month <= 2), month, day)
}

fn today_days() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| (d.as_secs() / 86_400) as i64)
}

fn iso(days: i64) -> String {
    let (y, m, d) = civil(days);
    format!("{y:04}-{m:02}-{d:02}")
}

/// Python round(x, 4) for the small-integer ratios here (half to even).
/// shortcut: rounds the binary value, differs from Python only on exact decimal ties, revisit if rates get digits.
fn round4(x: f64) -> f64 {
    (x * 10_000.0).round_ties_even() / 10_000.0
}

fn bucket(ms: i64) -> usize {
    BUCKETS.iter().position(|b| *b >= ms).unwrap_or(BUCKETS.len() - 1)
}

impl Store {
    pub fn from_env(tools: BTreeSet<String>) -> Self {
        let dir = std::env::var("DOCKERLOCAL_TOOL_USAGE_DIR").unwrap_or_else(|_| "/var/lib/dockerlocal-tool-usage".into());
        Self::new(
            PathBuf::from(dir).join("usage.sqlite3"),
            tools,
            std::env::var("DOCKERLOCAL_MCP_TOOL_USAGE").as_deref() != Ok("off"),
        )
    }

    pub fn new(path: PathBuf, tools: BTreeSet<String>, enabled: bool) -> Self {
        let mut tools = tools;
        tools.remove("tool_usage");
        Self {
            path,
            tools,
            enabled,
            state: Mutex::new(State {
                pending: BTreeMap::new(),
                count: 0,
                last_flush: Instant::now(),
                recording_errors: 0,
                dropped_calls: 0,
            }),
        }
    }

    fn connect(&self) -> rusqlite::Result<Connection> {
        if let Some(dir) = self.path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let conn = Connection::open(&self.path)?;
        conn.busy_timeout(Duration::from_millis(50))?;
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS usage(
            day TEXT NOT NULL, tool TEXT NOT NULL, bucket INTEGER NOT NULL,
            code TEXT NOT NULL, calls INTEGER NOT NULL, sum_ms INTEGER NOT NULL,
            max_ms INTEGER NOT NULL, PRIMARY KEY(day,tool,bucket,code))",
        )?;
        Ok(conn)
    }

    fn flush_locked(&self, state: &mut State) {
        if !self.enabled || state.pending.is_empty() {
            return;
        }
        let cutoff = iso(today_days() - (RETENTION_DAYS - 1));
        let write = || -> rusqlite::Result<()> {
            let mut conn = self.connect()?;
            let tx = conn.transaction()?;
            tx.execute("DELETE FROM usage WHERE day < ?", params![cutoff])?;
            for ((day, tool, bucket, code), [calls, sum_ms, max_ms]) in &state.pending {
                tx.execute(
                    "INSERT INTO usage VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(day,tool,bucket,code) DO UPDATE SET
                    calls=calls+excluded.calls, sum_ms=sum_ms+excluded.sum_ms,
                    max_ms=max(max_ms,excluded.max_ms)",
                    params![day, tool, *bucket as i64, code, calls, sum_ms, max_ms],
                )?;
            }
            tx.commit()
        };
        match write() {
            Ok(()) => {
                state.pending.clear();
                state.count = 0;
                state.last_flush = Instant::now();
            }
            Err(_) => {
                state.recording_errors += 1;
                // Keep a bounded retry buffer rather than silently lose a whole batch.
                if state.count >= 512 {
                    state.dropped_calls += state.count;
                    state.pending.clear();
                    state.count = 0;
                }
            }
        }
    }

    pub fn flush(&self) {
        let mut state = self.state.lock().unwrap_or_else(|p| p.into_inner());
        self.flush_locked(&mut state);
    }

    pub fn record(&self, name: &str, elapsed_ms: f64, code: &'static str) {
        if !self.enabled || !self.tools.contains(name) {
            return;
        }
        let code = if CODES.contains(&code) { code } else { "UNCLASSIFIED_ERROR" };
        let ms = (elapsed_ms.round_ties_even() as i64).clamp(0, 86_400_000);
        let mut state = self.state.lock().unwrap_or_else(|p| p.into_inner());
        let entry = state.pending.entry((iso(today_days()), name.into(), bucket(ms), code)).or_default();
        entry[0] += 1;
        entry[1] += ms;
        entry[2] = entry[2].max(ms);
        state.count += 1;
        if state.count >= 64 || state.last_flush.elapsed() >= Duration::from_secs(5) {
            self.flush_locked(&mut state);
        }
    }

    pub fn report(&self, days: i64, limit: usize, tool: Option<&str>) -> Result<Value, String> {
        if !(1..=RETENTION_DAYS).contains(&days) || !(1..=100).contains(&limit) {
            return Err("Invalid report bounds".into());
        }
        if tool.is_some_and(|t| !NAME.is_match(t)) {
            return Err("Invalid tool name".into());
        }
        let first = iso(today_days() - (days - 1));
        let today = iso(today_days());
        let mut state = self.state.lock().unwrap_or_else(|p| p.into_inner());
        self.flush_locked(&mut state);
        let mut rows: Vec<(String, String, i64, String, i64, i64, i64)> = Vec::new();
        if self.path.is_file() {
            let conn = self.connect().map_err(|e| e.to_string())?;
            let cutoff = iso(today_days() - (RETENTION_DAYS - 1));
            conn.execute("DELETE FROM usage WHERE day < ?", params![cutoff]).map_err(|e| e.to_string())?;
            let mut stmt = conn
                .prepare("SELECT day,tool,bucket,code,calls,sum_ms,max_ms FROM usage WHERE day BETWEEN ? AND ? AND (? IS NULL OR tool=?)")
                .map_err(|e| e.to_string())?;
            let found = stmt
                .query_map(params![first, today, tool, tool], |r| {
                    Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?))
                })
                .map_err(|e| e.to_string())?;
            for row in found {
                rows.push(row.map_err(|e| e.to_string())?);
            }
        }
        let (pending, errors, dropped) = (state.count, state.recording_errors, state.dropped_calls);
        drop(state);

        #[derive(Default)]
        struct Total {
            calls: i64,
            errors: i64,
            sum_ms: i64,
            max_ms: i64,
            bins: BTreeMap<usize, i64>,
            codes: BTreeMap<String, i64>,
        }
        let mut totals: HashMap<String, Total> = HashMap::new();
        let mut sampled: BTreeSet<String> = BTreeSet::new();
        for (day, name, bucket, code, n, elapsed, maximum) in rows {
            if !NAME.is_match(&name) || !(0..BUCKETS.len() as i64).contains(&bucket) || !CODES.contains(&code.as_str()) {
                continue;
            }
            sampled.insert(day);
            let a = totals.entry(name).or_default();
            a.calls += n;
            a.sum_ms += elapsed;
            a.max_ms = a.max_ms.max(maximum);
            *a.bins.entry(bucket as usize).or_default() += n;
            if code != "OK" {
                a.errors += n;
                *a.codes.entry(code).or_default() += n;
            }
        }
        let upper = |a: &Total, fraction: f64| -> Value {
            let rank = a.calls as f64 * fraction;
            let mut seen = 0;
            for (bucket, n) in &a.bins {
                seen += n;
                if seen as f64 >= rank {
                    return json!(BUCKETS[*bucket].min(a.max_ms));
                }
            }
            Value::Null
        };
        let mut ranked: Vec<(&String, &Total)> = totals.iter().collect();
        ranked.sort_by(|(an, a), (bn, b)| b.calls.cmp(&a.calls).then(an.cmp(bn)));
        let tools: Vec<Value> = ranked
            .iter()
            .map(|(name, a)| {
                json!({
                    "tool": name, "calls": a.calls, "errors": a.errors,
                    "error_rate": round4(a.errors as f64 / a.calls as f64),
                    "mean_ms": (a.sum_ms as f64 / a.calls as f64).round_ties_even() as i64,
                    "p50_upper_ms": upper(a, 0.50), "p95_upper_ms": upper(a, 0.95), "max_ms": a.max_ms,
                    "error_codes": a.codes.iter().map(|(k, v)| (k.clone(), json!(v))).collect::<Map<_, _>>(),
                })
            })
            .collect();
        let inventory: BTreeSet<&String> = self.tools.iter().filter(|n| tool.is_none_or(|t| t == n.as_str())).collect();
        let unobserved: Vec<&&String> = inventory.iter().filter(|n| !totals.contains_key(n.as_str())).collect();
        Ok(json!({
            "success": true, "enabled": self.enabled,
            "from_utc_day": first, "to_utc_day": today, "retention_days": RETENTION_DAYS,
            "recorded_calls": totals.values().map(|a| a.calls).sum::<i64>(),
            "recorded_errors": totals.values().map(|a| a.errors).sum::<i64>(),
            "registered_tool_count": inventory.len(),
            "unobserved_tools": unobserved,
            "tool_count": ranked.len(), "returned_count": limit.min(ranked.len()),
            "truncated": ranked.len() > limit, "days_with_samples": sampled,
            "pending_calls": pending, "recording_errors_since_start": errors, "dropped_calls_since_start": dropped,
            "measurement_scope": "MCP call middleware; excludes client/network latency. Success does not certify data completeness.",
            "percentile_method": "Histogram bucket upper bounds; rounded milliseconds.",
            "tools": tools.into_iter().take(limit).collect::<Vec<_>>(),
        }))
    }
}

/// tool_usage.py's `result_code`/`exception_code`, applied to what the router returned.
pub fn code_for(result: &Result<CallToolResponse, ErrorData>) -> &'static str {
    let complete = match result {
        Ok(CallToolResponse::Complete(r)) => r,
        Ok(_) => return "OK",
        Err(e) if e.code == ErrorCode::INVALID_PARAMS => return "VALIDATION",
        Err(_) => return "HANDLER_EXCEPTION",
    };
    if complete.is_error == Some(true) {
        // rmcp reports undecodable arguments as an error result; FastMCP raises pydantic's
        // ValidationError there, which tool_usage.py records as VALIDATION.
        let first = complete.content.first().and_then(|c| serde_json::to_value(c).ok());
        let text = first.as_ref().and_then(|c| c.get("text")).and_then(Value::as_str).unwrap_or("");
        return if text.starts_with("failed to deserialize parameters:") { "VALIDATION" } else { "HANDLER_EXCEPTION" };
    }
    let Some(data) = complete.structured_content.as_ref().and_then(Value::as_object) else { return "OK" };
    let state = data.get("state").and_then(Value::as_str);
    let success = data.get("success");
    let error = success == Some(&json!(false))
        || matches!(state, Some("error" | "timed_out" | "denied"))
        || (success != Some(&json!(true)) && data.get("error").is_some_and(crate::control::py_truthy));
    if !error {
        return "OK";
    }
    match state {
        Some("timed_out") => "TIMEOUT",
        Some("denied") => "AUTH",
        _ => data
            .get("error_code")
            .and_then(Value::as_str)
            .and_then(|c| CODES.iter().find(|k| **k == c && **k != "OK").copied())
            .unwrap_or("UNCLASSIFIED_ERROR"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rmcp::model::CallToolResult;

    #[test]
    fn dates_match_the_gregorian_calendar() {
        assert_eq!(iso(0), "1970-01-01");
        assert_eq!(iso(19_782), "2024-02-29");
        assert_eq!(iso(20_785), "2026-11-28");
        assert_eq!(iso(-1), "1969-12-31");
    }

    fn store(name: &str) -> Store {
        let dir = std::env::temp_dir().join(format!("usage-{name}-{}", uuid::Uuid::new_v4().simple()));
        Store::new(dir.join("usage.sqlite3"), ["containers_list", "repo_status", "tool_usage"].map(String::from).into(), true)
    }

    #[test]
    fn records_flushes_and_reports_like_python() {
        let s = store("report");
        for ms in [5.0, 30.0, 30.5, 2500.0] {
            s.record("containers_list", ms, "OK");
        }
        s.record("containers_list", 12.0, "VALIDATION");
        s.record("repo_status", 100.0, "bogus-code");
        s.record("tool_usage", 1.0, "OK");
        s.record("not_a_tool", 1.0, "OK");
        let r = s.report(7, 50, None).unwrap();
        assert_eq!((r["recorded_calls"].clone(), r["recorded_errors"].clone()), (json!(6), json!(2)));
        assert_eq!(r["registered_tool_count"], json!(2));
        assert_eq!(r["pending_calls"], json!(0));
        let top = &r["tools"][0];
        assert_eq!((top["tool"].clone(), top["calls"].clone(), top["errors"].clone()), (json!("containers_list"), json!(5), json!(1)));
        // 5+30+30+2500+12: 30.5 rounds to 30 (half to even), as Python round() does.
        assert_eq!(top["mean_ms"], json!(515));
        assert_eq!((top["p50_upper_ms"].clone(), top["max_ms"].clone()), (json!(50), json!(2500)));
        assert_eq!(top["error_codes"], json!({"VALIDATION": 1}));
        assert_eq!(r["tools"][1]["error_codes"], json!({"UNCLASSIFIED_ERROR": 1}));
        assert_eq!(s.report(7, 50, Some("repo_status")).unwrap()["unobserved_tools"], json!([]));
        assert!(s.report(31, 50, None).is_err());
        assert!(s.report(7, 101, None).is_err());
        assert!(s.report(7, 50, Some("Bad")).is_err());
        std::fs::remove_dir_all(s.path.parent().unwrap()).unwrap();
    }

    #[test]
    fn old_rows_are_purged_and_unknown_codes_ignored() {
        let s = store("purge");
        s.record("containers_list", 1.0, "OK");
        s.flush();
        let conn = s.connect().unwrap();
        conn.execute("INSERT INTO usage VALUES('2000-01-01','containers_list',0,'OK',9,9,9)", []).unwrap();
        conn.execute("INSERT INTO usage VALUES(?,'containers_list',1,'NOPE',9,9,9)", params![iso(today_days())]).unwrap();
        drop(conn);
        let r = s.report(30, 50, None).unwrap();
        assert_eq!(r["recorded_calls"], json!(1));
        assert_eq!(r["days_with_samples"], json!([iso(today_days())]));
        std::fs::remove_dir_all(s.path.parent().unwrap()).unwrap();
    }

    #[test]
    fn disabled_store_records_nothing() {
        let mut s = store("off");
        s.enabled = false;
        s.record("containers_list", 1.0, "OK");
        assert_eq!(s.state.lock().unwrap().count, 0);
    }

    #[test]
    fn result_codes_match_python() {
        let ok = |v: Value| Ok::<_, ErrorData>(CallToolResponse::from(CallToolResult::structured(v)));
        assert_eq!(code_for(&ok(json!({"result": []}))), "OK");
        assert_eq!(code_for(&ok(json!({"success": false}))), "UNCLASSIFIED_ERROR");
        assert_eq!(code_for(&ok(json!({"state": "timed_out"}))), "TIMEOUT");
        assert_eq!(code_for(&ok(json!({"state": "denied"}))), "AUTH");
        assert_eq!(code_for(&ok(json!({"error": "x", "error_code": "RATE_LIMIT"}))), "RATE_LIMIT");
        assert_eq!(code_for(&ok(json!({"success": true, "error": "x"}))), "OK");
        let mut failed = CallToolResult::structured(json!({}));
        failed.is_error = Some(true);
        assert_eq!(code_for(&Ok(CallToolResponse::from(failed))), "HANDLER_EXCEPTION");
        let undecodable = CallToolResult::error(vec![rmcp::model::ContentBlock::text(
            "failed to deserialize parameters: unknown variant",
        )]);
        assert_eq!(code_for(&Ok(CallToolResponse::from(undecodable))), "VALIDATION");
        assert_eq!(code_for(&Err(ErrorData::invalid_params("bad", None))), "VALIDATION");
    }
}
