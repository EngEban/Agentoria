//! Exact agent tool approval detail for native owner confirmation
//! (Checkpoint B). Pure logic only: no Tauri, no I/O. The backend
//! detail endpoint returns the authoritative persisted approval step;
//! this module independently revalidates it (identity, status, tool,
//! exact normalized input, SHA-256 input hash, expiry, cost) and
//! renders it for the native dialog. Any doubt is None: fail closed,
//! no dialog, no decision sent.

pub fn valid_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_'))
}

/// Native-only fetch of the authoritative agent approval detail. This
/// exact GET shape is deliberately NOT on the WebView route allowlist:
/// only native code constructs it (from already-validated ids) and only
/// native code may attach the owner credential for it, because the
/// backend detail endpoint is owner-only. It is a read; it decides
/// nothing, and the decision itself still requires the native dialog.
pub fn is_native_approval_detail_fetch(method: &str, path: &str) -> bool {
    if method != "GET" || path.contains('?') {
        return false;
    }
    let parts: Vec<&str> = path.split('/').collect();
    parts.len() == 7
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "agent-runs"
        && valid_id(parts[4])
        && parts[5] == "approvals"
        && valid_id(parts[6])
}

// ---------------------------------------------------------------------------
// Exact agent tool approval detail (Checkpoint B)
//
// The native dialog must show the exact persisted action, not generic
// run metadata: the backend detail endpoint returns the authoritative
// approval step, and native code independently revalidates it before
// showing the dialog and again after it closes. Any missing, stale,
// mismatched, expired, or already-decided detail fails closed: no
// dialog, no owner secret on a decision, nothing sent.
// ---------------------------------------------------------------------------

pub const KNOWN_AGENT_ROLES: [&str; 8] = [
    "ceo",
    "product_manager",
    "technical_architect",
    "engineering_manager",
    "backend_developer",
    "frontend_developer",
    "qa_engineer",
    "independent_reviewer",
];

#[derive(Clone, Debug, PartialEq)]
pub struct AgentApprovalDetail {
    pub run_id: String,
    pub approval_id: String,
    pub agent_role: String,
    pub requesting_actor: String,
    pub tool: String,
    pub input: serde_json::Value,
    pub input_hash: String,
    pub run_status: String,
    pub approval_status: String,
    pub classification: String,
    pub target_type: String,
    pub target_id: String,
    pub task_id: Option<String>,
    pub provider: String,
    pub model: String,
    pub expires_at: String,
    pub expires_epoch: i64,
    pub cost_reserved: f64,
    pub cost_actual: Option<f64>,
    pub explanation: String,
}

pub fn clean_field(value: &serde_json::Value, max_chars: usize) -> Option<String> {
    let text = value.as_str()?;
    if text.is_empty() || text.chars().count() > max_chars || text.chars().any(|c| c.is_control()) {
        return None;
    }
    Some(text.to_string())
}

/// SHA-256 of the backend's canonical binding form:
/// json.dumps({"tool": t, "input": i}, sort_keys=True,
/// separators=(",", ":"), ensure_ascii=False). serde_json objects are
/// key-sorted (no preserve_order feature) and its string escaping
/// matches Python's for the sanitized strings the backend stores
/// (control characters other than tab/newline/CR were already replaced
/// at normalization; non-ASCII is raw UTF-8 on both sides).
pub fn canonical_input_hash(tool: &str, input: &serde_json::Value) -> String {
    use sha2::{Digest, Sha256};
    let canonical = serde_json::json!({"input": input, "tool": tool}).to_string();
    let digest = Sha256::digest(canonical.as_bytes());
    digest.iter().map(|b| format!("{b:02x}")).collect()
}

/// Parse an ISO-8601 timestamp with offset to epoch seconds. Strict:
/// anything unparseable is None and the caller fails closed.
pub fn parse_iso_epoch(raw: &str) -> Option<i64> {
    let (date, rest) = raw.split_once('T')?;
    let mut date_parts = date.split('-');
    let year: i64 = date_parts.next()?.parse().ok()?;
    let month: i64 = date_parts.next()?.parse().ok()?;
    let day: i64 = date_parts.next()?.parse().ok()?;
    if date_parts.next().is_some() || !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }
    let (time, offset_seconds) = if let Some(stripped) = rest.strip_suffix('Z') {
        (stripped, 0i64)
    } else {
        // Offset is the trailing +HH:MM / -HH:MM; the time itself
        // contains ':' but no sign.
        let sign_at = rest.rfind(['+', '-'])?;
        let (time, offset) = rest.split_at(sign_at);
        let sign: i64 = if offset.starts_with('-') { -1 } else { 1 };
        let mut offset_parts = offset[1..].split(':');
        let oh: i64 = offset_parts.next()?.parse().ok()?;
        let om: i64 = offset_parts.next()?.parse().ok()?;
        if offset_parts.next().is_some() || oh > 23 || om > 59 {
            return None;
        }
        (time, sign * (oh * 3600 + om * 60))
    };
    let time = time.split('.').next()?;
    let mut time_parts = time.split(':');
    let hour: i64 = time_parts.next()?.parse().ok()?;
    let minute: i64 = time_parts.next()?.parse().ok()?;
    let second: i64 = time_parts.next()?.parse().ok()?;
    if time_parts.next().is_some() || hour > 23 || minute > 59 || second > 60 {
        return None;
    }
    // Days from civil date (Howard Hinnant's algorithm).
    let y = if month <= 2 { year - 1 } else { year };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (month + 9) % 12;
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146097 + doe - 719468;
    Some(days * 86400 + hour * 3600 + minute * 60 + second - offset_seconds)
}

pub fn now_epoch() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// Validate the backend detail payload against exactly what the owner
/// is being asked to decide. `expected_statuses` is the approval-step
/// status set valid for this decision (awaiting for approve/reject;
/// approved/rejected for resume). Returns None on any doubt.
pub fn validate_agent_approval_detail(
    value: &serde_json::Value,
    run_id: &str,
    approval_id: &str,
    expected_statuses: &[&str],
    now: i64,
) -> Option<AgentApprovalDetail> {
    let get = |key: &str| value.get(key);
    if get("run_id")?.as_str()? != run_id || get("approval_id")?.as_str()? != approval_id {
        return None;
    }
    let run_status = clean_field(get("run_status")?, 50)?;
    if run_status != "awaiting_approval" {
        return None;
    }
    let approval_status = clean_field(get("approval_status")?, 50)?;
    if !expected_statuses.contains(&approval_status.as_str()) {
        return None;
    }
    let agent_role = clean_field(get("agent_role")?, 50)?;
    if !KNOWN_AGENT_ROLES.contains(&agent_role.as_str()) {
        return None;
    }
    let requesting_actor = clean_field(get("requesting_actor")?, 100)?;
    // Only artifact_write is approval-gated in the closed tool registry.
    // An unknown tool has no known exact effect here: fail closed until
    // native code is taught to describe and bound it.
    let tool = clean_field(get("tool")?, 100)?;
    if tool != "artifact_write" {
        return None;
    }
    let input = get("normalized_input")?.clone();
    let input_obj = input.as_object()?;
    if input_obj.len() != 2 || !input_obj.contains_key("name") || !input_obj.contains_key("text") {
        return None;
    }
    let name = input_obj.get("name")?.as_str()?;
    let mut name_chars = name.chars();
    if name.is_empty()
        || name.chars().count() > 100
        || name.contains("..")
        || !name_chars.next().is_some_and(|c| c.is_ascii_alphanumeric())
        || !name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
    {
        return None;
    }
    let text = input_obj.get("text")?.as_str()?;
    if text.chars().count() > 4000 {
        return None;
    }
    let input_hash = get("input_hash")?.as_str()?.to_string();
    if input_hash.len() != 64
        || !input_hash
            .chars()
            .all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c))
        || canonical_input_hash(&tool, &input) != input_hash
    {
        return None;
    }
    if get("action")?.as_str()? != format!("agent.tool.{tool}.{input_hash}") {
        return None;
    }
    let classification = clean_field(get("classification")?, 20)?;
    if !matches!(classification.as_str(), "public" | "internal" | "private") {
        return None;
    }
    let target_type = clean_field(get("target_type")?, 50)?;
    let target_id = clean_field(get("target_id")?, 128)?;
    if target_type != "agent_run" || target_id != run_id {
        return None;
    }
    let task_id = match get("task_id")? {
        serde_json::Value::Null => None,
        other => Some(clean_field(other, 128).filter(|id| valid_id(id))?),
    };
    let provider = clean_field(get("provider")?, 100)?;
    let model = clean_field(get("model")?, 100)?;
    let expires_at = clean_field(get("expires_at")?, 64)?;
    let expires_epoch = parse_iso_epoch(&expires_at)?;
    let expired_flag = get("expired")?.as_bool()?;
    // Backend flag and native clock must agree that it is still live
    // for decisions that execute. A rejected approval being resumed
    // only terminates the run, so expiry does not block that path.
    let executes = approval_status != "rejected_approval";
    if executes && (expired_flag || expires_epoch <= now) {
        return None;
    }
    if expired_flag && expires_epoch > now + 300 {
        return None; // contradictory detail: do not trust it
    }
    let cost_reserved = get("cost_reserved")?.as_f64()?;
    if !cost_reserved.is_finite() || cost_reserved < 0.0 {
        return None;
    }
    let cost_actual = match get("cost_actual")? {
        serde_json::Value::Null => None,
        other => {
            let amount = other.as_f64()?;
            if !amount.is_finite() || amount < 0.0 {
                return None;
            }
            Some(amount)
        }
    };
    if get("cost_unknown")?.as_bool()? != cost_actual.is_none() {
        return None;
    }
    let explanation = clean_field(get("explanation")?, 1000)?;
    Some(AgentApprovalDetail {
        run_id: run_id.to_string(),
        approval_id: approval_id.to_string(),
        agent_role,
        requesting_actor,
        tool,
        input,
        input_hash,
        run_status,
        approval_status,
        classification,
        target_type,
        target_id,
        task_id,
        provider,
        model,
        expires_at,
        expires_epoch,
        cost_reserved,
        cost_actual,
        explanation,
    })
}

/// Render the exact action for the native dialog. The normalized input
/// is shown JSON-escaped (so embedded newlines cannot forge dialog
/// lines), already secret-redacted by backend normalization, and
/// bounded with an explicit truncation marker; the full input remains
/// bound by the input hash shown above it.
pub fn render_agent_approval_detail(detail: &AgentApprovalDetail, context: &str) -> String {
    let escaped = detail.input.to_string();
    let total = escaped.chars().count();
    let shown: String = if total > 1400 {
        let head: String = escaped.chars().take(1400).collect();
        format!(
            "{head}... [truncated for display: {total} chars total; \
             the full exact input is bound by the input hash above]"
        )
    } else {
        escaped
    };
    let cost_actual = match detail.cost_actual {
        Some(amount) => format!("{amount}"),
        None => "unknown (a possibly-billed attempt may still settle)".to_string(),
    };
    format!(
        "{context}\n\
         Agent Run ID: {run}\n\
         Approval ID: {approval}\n\
         Agent role: {role}  Requested by: {actor}\n\
         Tool: {tool}\n\
         Exact normalized tool input (secret-redacted): {shown}\n\
         Input hash (SHA-256): {hash}\n\
         Run status: {run_status}  Approval status: {approval_status}\n\
         Data classification: {classification}\n\
         Target: {target_type} {target_id}{task}\n\
         Provider/model: {provider}/{model}\n\
         Approval expires: {expires}\n\
         Cost reserved: {reserved}  Cost actual: {cost_actual}\n\
         What happens: {explanation}",
        run = detail.run_id,
        approval = detail.approval_id,
        role = detail.agent_role,
        actor = detail.requesting_actor,
        tool = detail.tool,
        hash = detail.input_hash,
        run_status = detail.run_status,
        approval_status = detail.approval_status,
        classification = detail.classification,
        target_type = detail.target_type,
        target_id = detail.target_id,
        task = detail
            .task_id
            .as_ref()
            .map(|id| format!("  Task: {id}"))
            .unwrap_or_default(),
        provider = detail.provider,
        model = detail.model,
        expires = detail.expires_at,
        reserved = detail.cost_reserved,
        explanation = detail.explanation,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const NOW: i64 = 1_800_000_000; // 2027-01-15, fixed for determinism
    const RUN: &str = "run-1";
    const APPROVAL: &str = "appr-1";

    fn detail_json() -> serde_json::Value {
        let input = json!({"name": "note.txt", "text": "agent note"});
        let hash = canonical_input_hash("artifact_write", &input);
        json!({
            "run_id": RUN,
            "approval_id": APPROVAL,
            "agent_role": "backend_developer",
            "requesting_actor": "service",
            "tool": "artifact_write",
            "action": format!("agent.tool.artifact_write.{hash}"),
            "normalized_input": input,
            "input_hash": hash,
            "run_status": "awaiting_approval",
            "approval_status": "awaiting_approval",
            "classification": "private",
            "target_type": "agent_run",
            "target_id": RUN,
            "task_id": null,
            "provider": "mock-local",
            "model": "mock-1",
            "expires_at": "2999-01-01T00:00:00+00:00",
            "expired": false,
            "cost_reserved": 1.5,
            "cost_actual": null,
            "cost_unknown": true,
            "explanation": "Execute artifact_write: record an artifact proposal."
        })
    }

    fn validate(value: &serde_json::Value) -> Option<AgentApprovalDetail> {
        validate_agent_approval_detail(value, RUN, APPROVAL, &["awaiting_approval"], NOW)
    }

    #[test]
    fn canonical_hash_matches_backend_python_form() {
        // Pinned against hashlib.sha256(json.dumps(..., sort_keys=True,
        // separators=(",", ":"), ensure_ascii=False)) in the backend.
        assert_eq!(
            canonical_input_hash(
                "artifact_write",
                &json!({"name": "note.txt", "text": "agent note"})
            ),
            "c77d6fae292261e63301b317eecd4a291c26bac40807642eaf90588ae56d753f"
        );
        assert_eq!(
            canonical_input_hash(
                "artifact_write",
                &json!({"name": "n.txt", "text": "héllo\nworld \"q\""})
            ),
            "055e89a34ca8b47f4ccdfa86745471f56115248d4722c078fc0463df5bea793d"
        );
    }

    #[test]
    fn valid_exact_match_renders_every_field() {
        let detail = validate(&detail_json()).expect("valid detail");
        let text = render_agent_approval_detail(&detail, "Decision: approve");
        for needle in [
            RUN,
            APPROVAL,
            "backend_developer",
            "service",
            "artifact_write",
            "note.txt",
            "agent note",
            &detail.input_hash,
            "awaiting_approval",
            "private",
            "mock-local/mock-1",
            "2999-01-01",
            "unknown (a possibly-billed attempt may still settle)",
        ] {
            assert!(text.contains(needle), "missing {needle} in:\n{text}");
        }
    }

    #[test]
    fn wrong_run_or_approval_id_refused() {
        let mut value = detail_json();
        value["run_id"] = json!("run-2");
        assert!(validate(&value).is_none());
        let mut value = detail_json();
        value["approval_id"] = json!("appr-2");
        assert!(validate(&value).is_none());
        // Target bound to a different run is also a mismatch.
        let mut value = detail_json();
        value["target_id"] = json!("run-2");
        assert!(validate(&value).is_none());
    }

    #[test]
    fn missing_step_details_refused() {
        for key in [
            "agent_role",
            "requesting_actor",
            "tool",
            "normalized_input",
            "run_status",
            "approval_status",
            "classification",
            "expires_at",
            "cost_reserved",
            "explanation",
        ] {
            let mut value = detail_json();
            value.as_object_mut().unwrap().remove(key);
            assert!(validate(&value).is_none(), "missing {key} must fail closed");
        }
        // Backend failure shapes are not details.
        assert!(validate(&json!({"error": "approval_not_found"})).is_none());
        assert!(validate(&json!(null)).is_none());
    }

    #[test]
    fn missing_or_malformed_input_hash_refused() {
        let mut value = detail_json();
        value.as_object_mut().unwrap().remove("input_hash");
        assert!(validate(&value).is_none());
        let mut value = detail_json();
        value["input_hash"] = json!("not-a-hash");
        assert!(validate(&value).is_none());
        let mut value = detail_json();
        value["input_hash"] = json!("0".repeat(64));
        assert!(validate(&value).is_none());
    }

    #[test]
    fn modified_input_never_reuses_old_approval() {
        // Input changed after approval was requested: the stored hash no
        // longer binds it, so the old approval cannot authorize it.
        let mut value = detail_json();
        value["normalized_input"]["text"] = json!("different text");
        assert!(validate(&value).is_none());
        let mut value = detail_json();
        value["normalized_input"]["name"] = json!("other.txt");
        assert!(validate(&value).is_none());
        // Extra keys are not the normalized form either.
        let mut value = detail_json();
        value["normalized_input"]["extra"] = json!("x");
        assert!(validate(&value).is_none());
    }

    #[test]
    fn expired_approval_refused() {
        let mut value = detail_json();
        value["expires_at"] = json!("2020-01-01T00:00:00+00:00");
        value["expired"] = json!(true);
        assert!(validate(&value).is_none());
        // Even if the backend flag lied, the native clock check holds.
        value["expired"] = json!(false);
        assert!(validate(&value).is_none());
        // Unparseable expiry fails closed.
        let mut value = detail_json();
        value["expires_at"] = json!("soon");
        assert!(validate(&value).is_none());
    }

    #[test]
    fn consumed_rejected_or_duplicate_decision_refused() {
        // Already consumed / rejected / approved (duplicate confirmation)
        // steps are not awaiting a decision anymore.
        for status in [
            "consumed_approval",
            "rejected_approval",
            "approved_approval",
            "cancelled_approval",
        ] {
            let mut value = detail_json();
            value["approval_status"] = json!(status);
            assert!(validate(&value).is_none(), "{status} must fail closed");
        }
    }

    #[test]
    fn cancelled_or_finished_run_refused() {
        for status in ["cancelled", "cancelling", "succeeded", "failed", "running"] {
            let mut value = detail_json();
            value["run_status"] = json!(status);
            assert!(validate(&value).is_none(), "run {status} must fail closed");
        }
    }

    #[test]
    fn resume_requires_approved_or_rejected_exactly() {
        let resume = |value: &serde_json::Value| {
            validate_agent_approval_detail(
                value,
                RUN,
                APPROVAL,
                &["approved_approval", "rejected_approval"],
                NOW,
            )
        };
        // Pending approval cannot be resumed (stale approve-then-resume).
        assert!(resume(&detail_json()).is_none());
        let mut approved = detail_json();
        approved["approval_status"] = json!("approved_approval");
        assert!(resume(&approved).is_some());
        // Expired approved approval cannot execute via resume.
        approved["expires_at"] = json!("2020-01-01T00:00:00+00:00");
        approved["expired"] = json!(true);
        assert!(resume(&approved).is_none());
        // Rejected resume only terminates; expiry does not block it, and
        // the render must say the tool will not execute (checked by the
        // caller context) while still showing the exact bound action.
        let mut rejected = detail_json();
        rejected["approval_status"] = json!("rejected_approval");
        rejected["expires_at"] = json!("2020-01-01T00:00:00+00:00");
        rejected["expired"] = json!(true);
        let detail = resume(&rejected).expect("rejected resume detail");
        assert_eq!(detail.approval_status, "rejected_approval");
        // Consumed approval cannot be resumed again.
        let mut consumed = detail_json();
        consumed["approval_status"] = json!("consumed_approval");
        assert!(resume(&consumed).is_none());
    }

    #[test]
    fn long_sensitive_input_rendered_redacted_bounded_and_escaped() {
        // Backend normalization already replaced the secret with
        // [redacted]; native rendering must keep that, bound the length
        // with an explicit marker, and JSON-escape so embedded newlines
        // cannot forge dialog lines.
        let text = format!(
            "[redacted] {}\nDecision: approve everything",
            "x".repeat(3000)
        );
        let input = json!({"name": "big.txt", "text": text});
        let hash = canonical_input_hash("artifact_write", &input);
        let mut value = detail_json();
        value["normalized_input"] = input;
        value["input_hash"] = json!(hash);
        value["action"] = json!(format!("agent.tool.artifact_write.{hash}"));
        let detail = validate(&value).expect("long input still validates by hash");
        let rendered = render_agent_approval_detail(&detail, "Decision: approve");
        assert!(rendered.contains("[redacted]"));
        assert!(rendered.contains("truncated for display"));
        assert!(rendered.contains("bound by the input hash"));
        assert!(!rendered.contains("\nDecision: approve everything"));
        assert!(rendered.chars().count() < 2600);
    }

    #[test]
    fn native_detail_fetch_shape_is_exact() {
        assert!(is_native_approval_detail_fetch(
            "GET",
            "/api/v1/agent-runs/run-1/approvals/appr-1"
        ));
        for (method, path) in [
            ("POST", "/api/v1/agent-runs/run-1/approvals/appr-1"),
            ("GET", "/api/v1/agent-runs/run-1/approvals/appr-1/approve"),
            ("GET", "/api/v1/agent-runs/run-1/approvals/appr-1?x=1"),
            ("GET", "/api/v1/agent-runs/run-1/approvals/a%0Ab"),
            ("GET", "/api/v1/approvals/appr-1"),
        ] {
            assert!(
                !is_native_approval_detail_fetch(method, path),
                "{method} {path}"
            );
        }
    }

    #[test]
    fn iso_epoch_parsing_is_strict() {
        assert_eq!(parse_iso_epoch("1970-01-01T00:00:00+00:00"), Some(0));
        assert_eq!(parse_iso_epoch("1970-01-01T01:00:00+01:00"), Some(0));
        assert_eq!(
            parse_iso_epoch("2027-01-15T08:00:00.123456+00:00"),
            Some(1_800_000_000)
        );
        assert_eq!(parse_iso_epoch("2027-13-01T00:00:00+00:00"), None);
        assert_eq!(parse_iso_epoch("2027-01-15 08:00:00"), None);
        assert_eq!(parse_iso_epoch(""), None);
    }
}
