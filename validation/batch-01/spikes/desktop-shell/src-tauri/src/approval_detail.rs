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

/// Render the exact action for the native dialog. The normalized
/// input is shown in full (H-02: no truncated tail the owner cannot
/// see; the dialog pages long text), JSON-escaped so embedded
/// newlines cannot forge dialog lines, already secret-redacted by
/// backend normalization, and bound by the input hash shown with it
/// as an additional check, never as a substitute for showing it.
pub fn render_agent_approval_detail(detail: &AgentApprovalDetail, context: &str) -> String {
    let shown = escape_format_chars(&detail.input.to_string());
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

/// Escape text for the native dialog as a quoted JSON-style string:
/// newlines/control characters cannot forge dialog lines, and
/// bidi/format characters cannot visually reorder what the owner
/// reads. The content is shown in full, never truncated (H-02):
/// the owner must see the exact tail of the action being confirmed,
/// so callers page the dialog instead of cutting the text.
/// Escape only control/format characters (bidi overrides, zero
/// width) in already-JSON-escaped text, leaving it readable.
pub fn escape_format_chars(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        if ch.is_control()
            || matches!(
                ch,
                '\u{200b}'..='\u{200f}'
                    | '\u{202a}'..='\u{202e}'
                    | '\u{2066}'..='\u{2069}'
                    | '\u{feff}'
            )
        {
            out.push_str(&format!("\\u{:04x}", ch as u32));
        } else {
            out.push(ch);
        }
    }
    out
}

pub fn escape_dialog_text(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c.is_control()
                || matches!(
                    c,
                    '\u{200b}'..='\u{200f}'
                        | '\u{202a}'..='\u{202e}'
                        | '\u{2066}'..='\u{2069}'
                        | '\u{feff}'
                ) =>
            {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// A backend field shown in full in the dialog. Returns None (fail
/// closed, no confirmation) when the field is not a string or is
/// longer than the backend's own bound for it: an over-long field
/// is never silently truncated to fit the dialog (H-02).
pub fn full_field(value: &serde_json::Value, max_chars: usize) -> Option<String> {
    let text = value.as_str()?;
    if text.chars().count() > max_chars {
        return None;
    }
    Some(text.to_string())
}

/// Split dialog text into sequential pages of at most `max_chars`
/// characters. Concatenating the pages reproduces the text exactly:
/// paging is how the full action is shown in a native dialog with
/// no scrollback, instead of truncating its tail (H-02).
pub fn dialog_pages(text: &str, max_chars: usize) -> Vec<String> {
    let mut pages = Vec::new();
    let mut current = String::new();
    let mut count = 0usize;
    for ch in text.chars() {
        if count == max_chars {
            pages.push(std::mem::take(&mut current));
            count = 0;
        }
        current.push(ch);
        count += 1;
    }
    if !current.is_empty() || pages.is_empty() {
        pages.push(current);
    }
    pages
}

/// The exact request body of an owner-confirmed action, parsed
/// natively before the dialog (H-02). The dialog must name what
/// will actually be sent -- a review decision, a retry risk
/// confirmation, a decision reason -- so any body that is not
/// exactly the shape the frontend/backend contract defines is
/// refused before any dialog is shown, never forwarded blind.
#[derive(Clone, Debug, PartialEq)]
pub enum OwnerActionBody {
    /// Execution review: mark the execution succeeded or failed.
    Review { decision: String },
    /// Execution retry, with the unknown-outcome risk flag.
    Retry { confirm_unknown_risk: bool },
    /// Approval approve/reject (control-plane and agent tool).
    Reason { reason: String },
    /// Agent run resume naming the decided approval.
    Resume { approval_id: String },
    /// Actions with no body parameters (cancel/recover).
    Empty,
}

pub fn parse_owner_action_body(
    kind: &str,
    body: Option<&serde_json::Value>,
) -> Option<OwnerActionBody> {
    let empty = serde_json::Value::Object(serde_json::Map::new());
    let body = match body {
        None => &empty,
        Some(value) if value.is_null() => &empty,
        Some(value) => value,
    };
    let object = body.as_object()?;
    // Exactly the contract keys: no missing, no extra. An extra key
    // is an effect the dialog did not show.
    let exact_keys = |keys: &[&str]| {
        object.len() == keys.len() && keys.iter().all(|key| object.contains_key(*key))
    };
    match kind {
        "review" => {
            if !exact_keys(&["decision"]) {
                return None;
            }
            let decision = object.get("decision")?.as_str()?;
            if !matches!(decision, "succeeded" | "failed") {
                return None;
            }
            Some(OwnerActionBody::Review {
                decision: decision.to_string(),
            })
        }
        "retry" => {
            // The backend body is optional; an absent flag is false
            // and is shown as such in the dialog.
            if object.is_empty() {
                return Some(OwnerActionBody::Retry {
                    confirm_unknown_risk: false,
                });
            }
            if !exact_keys(&["confirm_unknown_risk"]) {
                return None;
            }
            Some(OwnerActionBody::Retry {
                confirm_unknown_risk: object.get("confirm_unknown_risk")?.as_bool()?,
            })
        }
        "approve" | "reject" => {
            if object.is_empty() {
                return Some(OwnerActionBody::Reason {
                    reason: String::new(),
                });
            }
            if !exact_keys(&["reason"]) {
                return None;
            }
            // Backend bound for a decision reason; shown in full.
            let reason = full_field(object.get("reason")?, 1000)?;
            Some(OwnerActionBody::Reason { reason })
        }
        "resume" => {
            if !exact_keys(&["approval_id"]) {
                return None;
            }
            let approval_id = object.get("approval_id")?.as_str()?;
            if !valid_id(approval_id) {
                return None;
            }
            Some(OwnerActionBody::Resume {
                approval_id: approval_id.to_string(),
            })
        }
        "cancel" | "recover" => {
            if object.is_empty() {
                Some(OwnerActionBody::Empty)
            } else {
                None
            }
        }
        _ => None,
    }
}

// ---------------------------------------------------------------------------
// Owner confirmation prompt + post-dialog revalidation (HIGH-1)
//
// The integrated native confirmation path used to live only in main.rs
// wired to the real backend and MessageBoxW, so no test exercised it:
// deleting the fresh-prompt comparison or breaking a prompt branch
// stayed green. The decision logic is pure here -- prompt building
// takes an injected fetcher, dialog paging takes an injected answer,
// and post-dialog revalidation takes injected confirm/same-backend/
// fresh-state closures -- so every branch is regression-tested with
// fake JSON. main.rs keeps only the real I/O: backend fetches, the
// MessageBoxW itself, and holding the single-flight guard across the
// send. The one untestable remainder is the OS dialog widget: that a
// human sees each page and Yes/No maps to IDYES is Windows behavior,
// verified by the K1/K2 desktop runs, not by unit tests.
// ---------------------------------------------------------------------------

pub fn approval_decision(method: &str, path: &str) -> Option<(String, &'static str)> {
    // Both approval surfaces require native owner confirmation before
    // the owner secret is attached: Batch 02 control-plane approvals
    // (/api/v1/approvals/{id}/approve|reject) and Batch 04 agent tool
    // approvals (/api/v1/agent-runs/{run}/approvals/{id}/approve|reject).
    // The returned subject names exactly what the dialog asks about.
    if method != "POST" {
        return None;
    }
    let path_only = path.split('?').next().unwrap_or("");
    let parts: Vec<&str> = path_only.split('/').collect();
    let id_ok = |id: &str| {
        !id.is_empty()
            && id.len() <= 128
            && id
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_'))
    };
    let decision = match *parts.last()? {
        "approve" => "approve",
        "reject" => "reject",
        "cancel" => "cancel",
        "resume" => "resume",
        "recover" => "recover",
        "review" => "review",
        "retry" => "retry",
        _ => return None,
    };
    // Owner-only agent-run lifecycle actions reachable from the desktop:
    // cancel/resume may spend or stop external work, recover is
    // owner-only in the backend. Without native confirmation the
    // desktop session (service actor) could never perform them.
    if decision == "recover"
        && parts.len() == 5
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "agent-runs"
        && parts[4] == "recover"
    {
        return Some(("stale agent runs".to_string(), decision));
    }
    if matches!(decision, "cancel" | "resume")
        && parts.len() == 6
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "agent-runs"
        && id_ok(parts[4])
    {
        return Some((format!("agent run {}", parts[4]), decision));
    }
    if matches!(parts.last(), Some(&"review") | Some(&"retry"))
        && parts.len() == 6
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "executions"
        && id_ok(parts[4])
    {
        let verb = if parts[5] == "review" {
            "review"
        } else {
            "retry"
        };
        return Some((format!("execution {}", parts[4]), verb));
    }
    if !matches!(decision, "approve" | "reject") {
        return None;
    }
    if parts.len() == 6
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "approvals"
        && id_ok(parts[4])
    {
        Some((format!("approval {}", parts[4]), decision))
    } else if parts.len() == 8
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "agent-runs"
        && id_ok(parts[4])
        && parts[5] == "approvals"
        && id_ok(parts[6])
    {
        Some((
            format!("agent tool approval {} on run {}", parts[6], parts[4]),
            decision,
        ))
    } else {
        None
    }
}

/// What the dialog shows plus, for agent tool decisions, the validated
/// detail that must still match exactly after the dialog closes.
#[derive(Clone, Debug)]
pub struct OwnerPrompt {
    pub text: String,
    pub agent_approval: Option<(AgentApprovalDetail, Vec<&'static str>)>,
}

/// Human-readable detail for the native owner dialog. Pure apart from
/// the injected `fetch` (native code supplies the real backend reads;
/// tests supply fake JSON) and the injected clock `now`. Fetched natively
/// so the owner confirms an informed decision -- for agent tool
/// approvals the exact persisted action (see approval_detail), for
/// other owner actions the named target/requester and the exact
/// request body being sent -- not a bare UUID. The body is parsed
/// natively first (H-02): a review decision, retry risk flag, or
/// decision reason that the dialog does not show is never forwarded,
/// and a body of any other shape is refused before any dialog.
/// Fields are shown in full (the dialog pages long text); a field
/// longer than the backend's own bound refuses the confirmation
/// instead of being truncated. Any fetch or validation failure
/// refuses the decision (fail closed). The rendered text is
/// deterministic, so the caller re-renders after the dialog and
/// requires an identical prompt: a status or field that changed
/// while the dialog was open is never sent.
pub fn owner_prompt_with<F, N>(
    method: &str,
    path: &str,
    body: Option<&serde_json::Value>,
    mut now: N,
    mut fetch: F,
) -> Option<OwnerPrompt>
where
    F: FnMut(&str) -> Option<serde_json::Value>,
    N: FnMut() -> i64,
{
    let (subject, decision) = approval_decision(method, path)?;
    let parsed_body = parse_owner_action_body(decision, body)?;
    let path_only = path.split('?').next()?;
    let parts: Vec<&str> = path_only.split('/').collect();
    let plain = |text: String| OwnerPrompt {
        text,
        agent_approval: None,
    };
    let reason_line = match &parsed_body {
        OwnerActionBody::Reason { reason } => {
            format!("\nDecision reason sent: {}", escape_dialog_text(reason))
        }
        _ => String::new(),
    };
    // Agent tool approve/reject: exact persisted action or nothing.
    if parts.len() == 8 && parts[3] == "agent-runs" && matches!(decision, "approve" | "reject") {
        let expected = vec!["awaiting_approval"];
        if !valid_id(parts[4]) || !valid_id(parts[6]) {
            return None;
        }
        let value = fetch(&format!(
            "/api/v1/agent-runs/{}/approvals/{}",
            parts[4], parts[6]
        ))?;
        let detail = validate_agent_approval_detail(&value, parts[4], parts[6], &expected, now())?;
        let context = format!(
            "{subject}\nDecision: {decision} this exact tool action. Nothing executes until the run is also resumed.{reason_line}"
        );
        return Some(OwnerPrompt {
            text: render_agent_approval_detail(&detail, &context),
            agent_approval: Some((detail, expected)),
        });
    }
    // Resume: the body names the approval; native code revalidates the
    // exact bound action and whether resume executes it (approved) or
    // terminates the run without executing it (rejected). A pending,
    // consumed, cancelled, expired-approved, or mismatched approval
    // never reaches the dialog.
    if parts.len() == 6 && parts[3] == "agent-runs" && decision == "resume" {
        let OwnerActionBody::Resume { approval_id } = &parsed_body else {
            return None;
        };
        let expected = vec!["approved_approval", "rejected_approval"];
        if !valid_id(parts[4]) || !valid_id(approval_id) {
            return None;
        }
        let value = fetch(&format!(
            "/api/v1/agent-runs/{}/approvals/{approval_id}",
            parts[4]
        ))?;
        let detail =
            validate_agent_approval_detail(&value, parts[4], approval_id, &expected, now())?;
        let context = if detail.approval_status == "approved_approval" {
            format!(
                "{subject}\nDecision: resume and EXECUTE this exact approved tool action, then continue the run."
            )
        } else {
            format!(
                "{subject}\nDecision: resume after rejection. The tool below will NOT execute; the run terminates as approval_rejected."
            )
        };
        return Some(OwnerPrompt {
            text: render_agent_approval_detail(&detail, &context),
            agent_approval: Some((detail, expected)),
        });
    }
    // Control-plane approval approve/reject: the pending item exactly
    // as persisted, including the full execution input and both the
    // stored reason and the decision reason being sent.
    if parts.len() == 6 && parts[3] == "approvals" {
        let list = fetch("/api/v1/approvals?status=pending&limit=100")?;
        let item = list
            .get("items")?
            .as_array()?
            .iter()
            .find(|i| i.get("id").and_then(|v| v.as_str()) == Some(parts[4]))?;
        if item.get("status").and_then(|v| v.as_str()) != Some("pending") {
            return None;
        }
        let target_name = match item.get("target_name") {
            Some(serde_json::Value::Null) | None => String::new(),
            Some(value) => format!(" {}", escape_dialog_text(&full_field(value, 300)?)),
        };
        let mut detail = format!(
            "{subject}\nDecision: {decision} this approval.\nAction: {}\nTarget: {}{target_name} ({})\nRequested by: {}",
            escape_dialog_text(&full_field(item.get("action")?, 200)?),
            escape_dialog_text(&full_field(item.get("target_type")?, 50)?),
            escape_dialog_text(&full_field(item.get("target_id")?, 128)?),
            escape_dialog_text(&full_field(item.get("requested_by")?, 100)?),
        );
        if let Some(exec) = item.get("execution").filter(|e| !e.is_null()) {
            detail.push_str(&format!(
                "\nExecution: operation={} timeout={}s input={}",
                escape_dialog_text(&full_field(exec.get("operation")?, 50)?),
                exec.get("timeout_seconds")?.as_u64()?,
                escape_dialog_text(&full_field(exec.get("input_text")?, 2000)?),
            ));
        }
        if let Some(reason) = item.get("reason").filter(|r| !r.is_null()) {
            detail.push_str(&format!(
                "\nStored reason: {}",
                escape_dialog_text(&full_field(reason, 1000)?)
            ));
        }
        detail.push_str(&reason_line);
        return Some(plain(detail));
    }
    // Execution review/retry: the exact body decision/risk flag and
    // the execution's current status, which must be a status the
    // backend transition actually allows from.
    if parts.len() == 6 && parts[3] == "executions" {
        let exec = fetch(&format!("/api/v1/executions/{}", parts[4]))?;
        let status = full_field(exec.get("status")?, 50)?;
        let decision_line = match &parsed_body {
            OwnerActionBody::Review { decision: review } => {
                if status != "awaiting_review" {
                    return None;
                }
                format!(
                    "Decision: review this execution as \"{review}\" (the exact decision sent)."
                )
            }
            OwnerActionBody::Retry {
                confirm_unknown_risk,
            } => {
                if !matches!(status.as_str(), "failed" | "interrupted" | "unknown") {
                    return None;
                }
                if status == "unknown" && !confirm_unknown_risk {
                    return None;
                }
                format!(
                    "Decision: retry this execution. confirm_unknown_risk sent: {confirm_unknown_risk}{}",
                    if status == "unknown" {
                        " -- the previous outcome is UNKNOWN and may already have taken effect; retrying can duplicate it."
                    } else {
                        ""
                    }
                )
            }
            _ => return None,
        };
        return Some(plain(format!(
            "{subject}\n{decision_line}\nOperation: {} status: {} requested by: {} timeout: {}s input hash: {}",
            escape_dialog_text(&full_field(exec.get("operation")?, 50)?),
            escape_dialog_text(&status),
            escape_dialog_text(&full_field(exec.get("requested_by")?, 100)?),
            exec.get("timeout_seconds")?.as_u64()?,
            escape_dialog_text(&full_field(exec.get("input_hash")?, 128)?),
        )));
    }
    if parts.len() == 6 && parts[3] == "agent-runs" && decision == "cancel" {
        // Cancel: generic run detail is proportionate; no tool executes.
        let run = fetch(&format!("/api/v1/agent-runs/{}", parts[4]))?;
        return Some(plain(format!(
            "{subject}\nDecision: cancel this agent run.\nRun status: {} classification: {} provider: {}",
            escape_dialog_text(&full_field(run.get("status")?, 50)?),
            escape_dialog_text(&full_field(run.get("classification")?, 50)?),
            escape_dialog_text(&full_field(run.get("provider")?, 100)?),
        )));
    }
    if decision == "recover" {
        return Some(plain(format!(
            "{subject}\nDecision: recover stale agent runs (mark interrupted/cancelled per backend rules; nothing is resumed or executed)."
        )));
    }
    None
}

/// Characters of prompt text per native dialog page. The full prompt
/// is paged, never truncated (H-02).
pub const DIALOG_PAGE_CHARS: usize = 1200;

/// Page the full prompt through sequential native dialogs. Pure apart
/// from the injected `answer` (main.rs supplies MessageBoxW with
/// default No; tests supply scripted answers): every page must be
/// answered Yes, in order, and a No on any page -- including a
/// continue-reading page -- cancels immediately without showing the
/// remaining pages.
pub fn confirm_dialog_pages(
    prompt: &str,
    decision: &str,
    mut answer: impl FnMut(&str) -> bool,
) -> bool {
    let pages = dialog_pages(prompt, DIALOG_PAGE_CHARS);
    let total = pages.len();
    for (index, page) in pages.iter().enumerate() {
        let last = index + 1 == total;
        let instruction = if last {
            format!(
                "Confirm this exact decision ({decision})? Only confirm if you \
                 personally requested it."
            )
        } else {
            "Choose Yes to continue reading the exact action. Choosing No \
             cancels; nothing is sent."
                .to_string()
        };
        let text = format!(
            "Agentoria owner confirmation (page {} of {total})\n\n{page}\n\n{instruction}",
            index + 1
        );
        if !answer(&text) {
            return false;
        }
    }
    true
}

/// Single-flight guard for the owner dialog: a second owner action
/// while one confirmation is open (or being sent -- the caller holds
/// the guard until the forward completes) is refused, never stacked.
pub fn try_lock_owner_dialog(
    mutex: &std::sync::Mutex<()>,
) -> Result<std::sync::MutexGuard<'_, ()>, String> {
    mutex
        .try_lock()
        .map_err(|_| "another owner confirmation is already open".to_string())
}

/// Post-dialog revalidation, in the exact order the send depends on:
/// the owner confirmed the shown text; the backend is still the same
/// instance that produced it; a freshly rendered prompt is identical
/// to the shown one (state that changed while the dialog was open is
/// never sent); and for agent tool decisions the re-fetched validated
/// detail is byte-identical to the shown detail. Each step
/// short-circuits: a decline never re-reads backend state, a backend
/// restart never renders a fresh prompt, and a changed prompt never
/// re-fetches the agent detail. Pure apart from the injected closures.
pub fn verify_owner_confirmation<Confirm, SameBackend, FreshPrompt, FreshAgent>(
    shown: &OwnerPrompt,
    decision: &str,
    confirm: Confirm,
    same_backend: SameBackend,
    fresh_prompt: FreshPrompt,
    fresh_agent: FreshAgent,
) -> Result<(), String>
where
    Confirm: FnOnce(&str, &str) -> bool,
    SameBackend: FnOnce() -> Result<bool, String>,
    FreshPrompt: FnOnce() -> Option<OwnerPrompt>,
    FreshAgent: FnOnce(&AgentApprovalDetail, &[&str]) -> Option<AgentApprovalDetail>,
{
    if !confirm(&shown.text, decision) {
        return Err(
            "owner confirmation declined or unavailable; approval decision not sent".to_string(),
        );
    }
    // Backend may have restarted during the dialog: the confirmed
    // decision must go to the same backend instance whose details
    // were shown.
    if !same_backend()? {
        return Err("backend restarted during confirmation; decision not sent".to_string());
    }
    // Re-render the prompt from fresh backend state and require it
    // identical to what was shown (H-02): execution status, approval
    // fields, run status, or the parsed body changing during the
    // dialog refuses the send. Agent approvals additionally require
    // the byte-identical validated detail below.
    let fresh = fresh_prompt().ok_or_else(|| {
        "decision details changed during confirmation; decision not sent".to_string()
    })?;
    if fresh.text != shown.text {
        return Err("decision details changed during confirmation; decision not sent".to_string());
    }
    // The exact agent action must still be the persisted one: re-fetch
    // and require byte-identical validated detail (same run/approval/
    // tool/input/hash/status/expiry). A decision made, consumed,
    // cancelled, expired, or altered while the dialog was open is
    // never sent.
    if let Some((shown_detail, expected)) = &shown.agent_approval {
        let fresh_detail = fresh_agent(shown_detail, expected).ok_or_else(|| {
            "approval details changed during confirmation; decision not sent".to_string()
        })?;
        if fresh_detail != *shown_detail {
            return Err(
                "approval details changed during confirmation; decision not sent".to_string(),
            );
        }
    }
    Ok(())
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
    fn long_sensitive_input_rendered_redacted_in_full_and_escaped() {
        // Backend normalization already replaced the secret with
        // [redacted]; native rendering must keep that, show the input
        // in full including its tail (H-02: the dialog pages long
        // text instead of truncating it), and JSON-escape so embedded
        // newlines cannot forge dialog lines.
        let text = format!(
            "[redacted] {}\nDecision: approve everything TAILMARKER",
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
        assert!(!rendered.contains("truncated"));
        // The exact tail is visible, past the old 1400-char cut.
        assert!(rendered.chars().count() > 3000);
        assert!(rendered.contains("TAILMARKER"));
        assert!(!rendered.contains("\nDecision: approve everything"));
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
    fn owner_action_body_exact_shape_only() {
        // Review decision is parsed verbatim; anything else refuses.
        assert_eq!(
            parse_owner_action_body("review", Some(&json!({"decision": "succeeded"}))),
            Some(OwnerActionBody::Review {
                decision: "succeeded".to_string()
            })
        );
        assert_eq!(
            parse_owner_action_body("review", Some(&json!({"decision": "failed"}))),
            Some(OwnerActionBody::Review {
                decision: "failed".to_string()
            })
        );
        for body in [
            json!({}),
            json!({"decision": "approved"}),
            json!({"decision": "succeeded", "extra": 1}),
            json!({"decision": 1}),
            json!(null),
            json!("succeeded"),
        ] {
            assert!(
                parse_owner_action_body("review", Some(&body)).is_none(),
                "{body}"
            );
        }
        assert!(parse_owner_action_body("review", None).is_none());
        // Retry risk flag: absent means false, shown as such.
        assert_eq!(
            parse_owner_action_body("retry", None),
            Some(OwnerActionBody::Retry {
                confirm_unknown_risk: false
            })
        );
        assert_eq!(
            parse_owner_action_body("retry", Some(&json!({"confirm_unknown_risk": true}))),
            Some(OwnerActionBody::Retry {
                confirm_unknown_risk: true
            })
        );
        assert!(
            parse_owner_action_body("retry", Some(&json!({"confirm_unknown_risk": "yes"})))
                .is_none()
        );
        assert!(parse_owner_action_body(
            "retry",
            Some(&json!({"confirm_unknown_risk": true, "decision": "failed"}))
        )
        .is_none());
        // Approval reason: bounded, exact keys, empty allowed.
        assert_eq!(
            parse_owner_action_body("approve", Some(&json!({"reason": "looks right"}))),
            Some(OwnerActionBody::Reason {
                reason: "looks right".to_string()
            })
        );
        assert_eq!(
            parse_owner_action_body("reject", Some(&json!({}))),
            Some(OwnerActionBody::Reason {
                reason: String::new()
            })
        );
        assert!(
            parse_owner_action_body("approve", Some(&json!({"reason": "x".repeat(1001)})))
                .is_none()
        );
        assert!(parse_owner_action_body(
            "approve",
            Some(&json!({"reason": "", "decision": "succeeded"}))
        )
        .is_none());
        // Resume names exactly one valid approval id.
        assert_eq!(
            parse_owner_action_body("resume", Some(&json!({"approval_id": "appr-1"}))),
            Some(OwnerActionBody::Resume {
                approval_id: "appr-1".to_string()
            })
        );
        assert!(parse_owner_action_body("resume", Some(&json!({"approval_id": "a/b"}))).is_none());
        assert!(parse_owner_action_body("resume", Some(&json!({}))).is_none());
        // Cancel/recover take no parameters at all.
        assert_eq!(
            parse_owner_action_body("cancel", Some(&json!({}))),
            Some(OwnerActionBody::Empty)
        );
        assert!(parse_owner_action_body("cancel", Some(&json!({"reason": "x"}))).is_none());
        assert!(parse_owner_action_body("bogus", Some(&json!({}))).is_none());
    }

    #[test]
    fn dialog_pages_reproduce_full_text() {
        let text = "x".repeat(5000) + "TAILMARKER";
        let pages = dialog_pages(&text, 1200);
        assert!(pages.iter().all(|page| page.chars().count() <= 1200));
        assert_eq!(pages.concat(), text);
        assert!(pages.last().unwrap().contains("TAILMARKER"));
        assert_eq!(dialog_pages("short", 1200), vec!["short".to_string()]);
        assert_eq!(dialog_pages("", 1200), vec![String::new()]);
        // Multi-byte characters are never split.
        let unicode = "é".repeat(2500);
        assert_eq!(dialog_pages(&unicode, 1200).concat(), unicode);
    }

    #[test]
    fn dialog_escaping_and_full_field_bounds() {
        assert_eq!(
            escape_dialog_text("a\nDecision: approve"),
            "\"a\\nDecision: approve\""
        );
        assert!(!escape_dialog_text("x\u{202e}y").contains('\u{202e}'));
        assert_eq!(full_field(&json!("abc"), 3), Some("abc".to_string()));
        assert_eq!(full_field(&json!("abcd"), 3), None);
        assert_eq!(full_field(&json!(42), 3), None);
        assert_eq!(full_field(&json!(null), 3), None);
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

    // -----------------------------------------------------------------
    // HIGH-1: integrated native confirmation path. Prompt building,
    // dialog paging, post-dialog revalidation, and single-flight are
    // exercised here with fake JSON / scripted answers; only the OS
    // MessageBoxW widget itself is outside unit-test reach.
    // -----------------------------------------------------------------

    fn prompt_with(
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        routes: &[(&str, serde_json::Value)],
    ) -> Option<OwnerPrompt> {
        owner_prompt_with(
            method,
            path,
            body,
            || NOW,
            |fetch_path| {
                routes
                    .iter()
                    .find(|(route, _)| *route == fetch_path)
                    .map(|(_, value)| value.clone())
            },
        )
    }

    fn approvals_list() -> serde_json::Value {
        json!({"items": [{
            "id": "appr-9",
            "status": "pending",
            "action": "execution.create",
            "target_type": "project",
            "target_id": "proj-1",
            "target_name": "Apollo",
            "requested_by": "service",
            "execution": {
                "operation": "shell",
                "timeout_seconds": 30,
                "input_text": format!("run the thing {}INPUTTAIL", "i".repeat(500))
            },
            "reason": "stored reason from requester"
        }]})
    }

    #[test]
    fn owner_prompt_approvals_branch_shows_exact_action_and_full_reason() {
        let reason = format!("{}REASONTAIL", "r".repeat(900));
        for decision in ["approve", "reject"] {
            let fetched = std::cell::RefCell::new(Vec::new());
            let prompt = owner_prompt_with(
                "POST",
                &format!("/api/v1/approvals/appr-9/{decision}"),
                Some(&json!({"reason": reason})),
                || NOW,
                |fetch_path| {
                    fetched.borrow_mut().push(fetch_path.to_string());
                    Some(approvals_list())
                },
            )
            .expect("pending approval prompt");
            assert_eq!(
                fetched.into_inner(),
                vec!["/api/v1/approvals?status=pending&limit=100".to_string()]
            );
            assert!(prompt.agent_approval.is_none());
            for needle in [
                "approval appr-9",
                &format!("Decision: {decision} this approval."),
                "Action: \"execution.create\"",
                "Target: \"project\" \"Apollo\" (\"proj-1\")",
                "Requested by: \"service\"",
                "operation=\"shell\" timeout=30s",
                "INPUTTAIL",
                "Stored reason: \"stored reason from requester\"",
                "REASONTAIL",
            ] {
                assert!(
                    prompt.text.contains(needle),
                    "missing {needle} in:\n{}",
                    prompt.text
                );
            }
            // The decision reason is shown in full, never truncated.
            assert!(prompt.text.contains(&reason));
        }
    }

    #[test]
    fn owner_prompt_approvals_refuses_non_pending_missing_or_failed_fetch() {
        let path = "/api/v1/approvals/appr-9/approve";
        let mut decided = approvals_list();
        decided["items"][0]["status"] = json!("approved");
        assert!(prompt_with(
            "POST",
            path,
            Some(&json!({})),
            &[("/api/v1/approvals?status=pending&limit=100", decided)]
        )
        .is_none());
        // A different pending item is not this approval.
        let mut other = approvals_list();
        other["items"][0]["id"] = json!("appr-10");
        assert!(prompt_with(
            "POST",
            path,
            Some(&json!({})),
            &[("/api/v1/approvals?status=pending&limit=100", other)]
        )
        .is_none());
        // Fetch failure / malformed list: fail closed, no blind dialog.
        assert!(prompt_with("POST", path, Some(&json!({})), &[]).is_none());
        assert!(prompt_with(
            "POST",
            path,
            Some(&json!({})),
            &[(
                "/api/v1/approvals?status=pending&limit=100",
                json!({"error": "x"})
            )]
        )
        .is_none());
    }

    fn execution_json(status: &str) -> serde_json::Value {
        json!({
            "status": status,
            "operation": "shell",
            "requested_by": "service",
            "timeout_seconds": 45,
            "input_hash": "abc123hash"
        })
    }

    #[test]
    fn owner_prompt_review_shows_exact_decision_literal() {
        for review in ["succeeded", "failed"] {
            let prompt = prompt_with(
                "POST",
                "/api/v1/executions/exec-1/review",
                Some(&json!({"decision": review})),
                &[(
                    "/api/v1/executions/exec-1",
                    execution_json("awaiting_review"),
                )],
            )
            .expect("review prompt");
            assert!(prompt.text.contains(&format!(
                "Decision: review this execution as \"{review}\" (the exact decision sent)."
            )));
            assert!(prompt.text.contains("execution exec-1"));
            assert!(prompt.text.contains("status: \"awaiting_review\""));
            assert!(prompt.text.contains("input hash: \"abc123hash\""));
        }
        // Review is only confirmable from awaiting_review.
        for status in ["failed", "succeeded", "running", "unknown"] {
            assert!(
                prompt_with(
                    "POST",
                    "/api/v1/executions/exec-1/review",
                    Some(&json!({"decision": "succeeded"})),
                    &[("/api/v1/executions/exec-1", execution_json(status))],
                )
                .is_none(),
                "review from {status} must fail closed"
            );
        }
    }

    #[test]
    fn owner_prompt_retry_shows_risk_flag_and_unknown_warning() {
        // Unknown outcome + explicit risk confirmation: both shown.
        let prompt = prompt_with(
            "POST",
            "/api/v1/executions/exec-1/retry",
            Some(&json!({"confirm_unknown_risk": true})),
            &[("/api/v1/executions/exec-1", execution_json("unknown"))],
        )
        .expect("unknown retry prompt");
        assert!(prompt
            .text
            .contains("Decision: retry this execution. confirm_unknown_risk sent: true"));
        assert!(prompt.text.contains("previous outcome is UNKNOWN"));
        assert!(prompt.text.contains("retrying can duplicate it"));
        // Unknown outcome without the risk flag never reaches a dialog.
        assert!(prompt_with(
            "POST",
            "/api/v1/executions/exec-1/retry",
            Some(&json!({"confirm_unknown_risk": false})),
            &[("/api/v1/executions/exec-1", execution_json("unknown"))],
        )
        .is_none());
        assert!(prompt_with(
            "POST",
            "/api/v1/executions/exec-1/retry",
            None,
            &[("/api/v1/executions/exec-1", execution_json("unknown"))],
        )
        .is_none());
        // Ordinary failure: absent flag is shown as false, no warning.
        let prompt = prompt_with(
            "POST",
            "/api/v1/executions/exec-1/retry",
            None,
            &[("/api/v1/executions/exec-1", execution_json("failed"))],
        )
        .expect("failed retry prompt");
        assert!(prompt.text.contains("confirm_unknown_risk sent: false"));
        assert!(!prompt.text.contains("UNKNOWN"));
        // Retry from a non-retryable status fails closed.
        for status in ["succeeded", "running", "awaiting_review"] {
            assert!(
                prompt_with(
                    "POST",
                    "/api/v1/executions/exec-1/retry",
                    Some(&json!({"confirm_unknown_risk": true})),
                    &[("/api/v1/executions/exec-1", execution_json(status))],
                )
                .is_none(),
                "retry from {status} must fail closed"
            );
        }
    }

    #[test]
    fn owner_prompt_agent_decision_shows_exact_detail_and_reason() {
        let reason = format!("{}AGENTREASONTAIL", "r".repeat(900));
        for decision in ["approve", "reject"] {
            let fetched = std::cell::RefCell::new(Vec::new());
            let prompt = owner_prompt_with(
                "POST",
                &format!("/api/v1/agent-runs/{RUN}/approvals/{APPROVAL}/{decision}"),
                Some(&json!({"reason": reason})),
                || NOW,
                |fetch_path| {
                    fetched.borrow_mut().push(fetch_path.to_string());
                    Some(detail_json())
                },
            )
            .expect("agent approval prompt");
            assert_eq!(
                fetched.into_inner(),
                vec![format!("/api/v1/agent-runs/{RUN}/approvals/{APPROVAL}")]
            );
            assert!(prompt
                .text
                .contains(&format!("agent tool approval {APPROVAL} on run {RUN}")));
            assert!(prompt
                .text
                .contains(&format!("Decision: {decision} this exact tool action.")));
            assert!(prompt.text.contains("AGENTREASONTAIL"));
            assert!(prompt.text.contains(&reason));
            // Exact persisted action detail is in the prompt...
            assert!(prompt.text.contains("artifact_write"));
            assert!(prompt.text.contains("note.txt"));
            // ...and bound for post-dialog revalidation.
            let (detail, expected) = prompt.agent_approval.expect("bound agent detail");
            assert_eq!(detail.run_id, RUN);
            assert_eq!(detail.approval_id, APPROVAL);
            assert_eq!(expected, vec!["awaiting_approval"]);
        }
        // Already-decided detail never reaches the dialog.
        let mut decided = detail_json();
        decided["approval_status"] = json!("approved_approval");
        assert!(prompt_with(
            "POST",
            &format!("/api/v1/agent-runs/{RUN}/approvals/{APPROVAL}/approve"),
            Some(&json!({})),
            &[(
                &format!("/api/v1/agent-runs/{RUN}/approvals/{APPROVAL}"),
                decided
            )],
        )
        .is_none());
    }

    #[test]
    fn owner_prompt_resume_distinguishes_execute_from_terminate() {
        let route = format!("/api/v1/agent-runs/{RUN}/approvals/{APPROVAL}");
        let mut approved = detail_json();
        approved["approval_status"] = json!("approved_approval");
        let prompt = prompt_with(
            "POST",
            &format!("/api/v1/agent-runs/{RUN}/resume"),
            Some(&json!({"approval_id": APPROVAL})),
            &[(&route, approved)],
        )
        .expect("approved resume prompt");
        assert!(prompt
            .text
            .contains("Decision: resume and EXECUTE this exact approved tool action"));
        assert!(prompt.text.contains("artifact_write"));
        let (_, expected) = prompt.agent_approval.expect("bound agent detail");
        assert_eq!(expected, vec!["approved_approval", "rejected_approval"]);

        let mut rejected = detail_json();
        rejected["approval_status"] = json!("rejected_approval");
        let prompt = prompt_with(
            "POST",
            &format!("/api/v1/agent-runs/{RUN}/resume"),
            Some(&json!({"approval_id": APPROVAL})),
            &[(&route, rejected)],
        )
        .expect("rejected resume prompt");
        assert!(prompt.text.contains("will NOT execute"));
        assert!(prompt.text.contains("approval_rejected"));
        assert!(!prompt.text.contains("EXECUTE this exact"));

        // A still-pending approval cannot be resumed.
        assert!(prompt_with(
            "POST",
            &format!("/api/v1/agent-runs/{RUN}/resume"),
            Some(&json!({"approval_id": APPROVAL})),
            &[(&route, detail_json())],
        )
        .is_none());
    }

    #[test]
    fn owner_prompt_cancel_and_recover_branches() {
        let prompt = prompt_with(
            "POST",
            &format!("/api/v1/agent-runs/{RUN}/cancel"),
            Some(&json!({})),
            &[(
                &format!("/api/v1/agent-runs/{RUN}"),
                json!({"status": "running", "classification": "private", "provider": "mock-local"}),
            )],
        )
        .expect("cancel prompt");
        assert!(prompt.text.contains(&format!("agent run {RUN}")));
        assert!(prompt.text.contains("Decision: cancel this agent run."));
        assert!(prompt.text.contains("Run status: \"running\""));
        assert!(prompt.text.contains("classification: \"private\""));
        assert!(prompt.text.contains("provider: \"mock-local\""));
        assert!(prompt.agent_approval.is_none());
        // Cancel with a failed run fetch fails closed.
        assert!(prompt_with(
            "POST",
            &format!("/api/v1/agent-runs/{RUN}/cancel"),
            Some(&json!({})),
            &[],
        )
        .is_none());

        // Recover needs no fetch at all and says nothing executes.
        let fetches = std::cell::Cell::new(0);
        let prompt = owner_prompt_with(
            "POST",
            "/api/v1/agent-runs/recover",
            Some(&json!({})),
            || NOW,
            |_| {
                fetches.set(fetches.get() + 1);
                None
            },
        )
        .expect("recover prompt");
        assert_eq!(fetches.get(), 0);
        assert!(prompt.text.contains("stale agent runs"));
        assert!(prompt.text.contains("Decision: recover stale agent runs"));
        assert!(prompt.text.contains("nothing is resumed or executed"));
    }

    #[test]
    fn owner_prompt_refuses_unshown_body_before_any_fetch() {
        // A body field the dialog would not show is refused before the
        // backend is even read: no fetch, no dialog, nothing sent.
        for (path, body) in [
            (
                "/api/v1/executions/exec-1/review",
                json!({"decision": "succeeded", "extra": 1}),
            ),
            (
                "/api/v1/executions/exec-1/retry",
                json!({"confirm_unknown_risk": "yes"}),
            ),
            (
                "/api/v1/approvals/appr-9/approve",
                json!({"reason": "x".repeat(1001)}),
            ),
            ("/api/v1/agent-runs/run-1/cancel", json!({"reason": "x"})),
            ("/api/v1/agent-runs/run-1/resume", json!({})),
        ] {
            let fetches = std::cell::Cell::new(0);
            let prompt = owner_prompt_with(
                "POST",
                path,
                Some(&body),
                || NOW,
                |_| {
                    fetches.set(fetches.get() + 1);
                    Some(json!({}))
                },
            );
            assert!(prompt.is_none(), "{path} {body}");
            assert_eq!(fetches.get(), 0, "{path} must not fetch");
        }
        // Non-owner routes and non-POST never build a prompt.
        assert!(prompt_with("GET", "/api/v1/approvals/appr-9/approve", None, &[]).is_none());
        assert!(prompt_with("POST", "/api/v1/projects", Some(&json!({})), &[]).is_none());
    }

    #[test]
    fn confirm_dialog_pages_shows_full_text_across_pages() {
        let prompt = format!("START{}MIDDLE{}ENDTAIL", "x".repeat(2500), "y".repeat(2500));
        let shown = std::cell::RefCell::new(Vec::new());
        let confirmed = confirm_dialog_pages(&prompt, "approve", |page_text| {
            shown.borrow_mut().push(page_text.to_string());
            true
        });
        assert!(confirmed);
        let shown = shown.into_inner();
        assert_eq!(shown.len(), 5);
        // Concatenating the page bodies reproduces the prompt exactly:
        // paging shows the tail instead of truncating it.
        let mut rebuilt = String::new();
        for (index, page_text) in shown.iter().enumerate() {
            assert!(
                page_text.starts_with(&format!(
                    "Agentoria owner confirmation (page {} of 5)\n\n",
                    index + 1
                )),
                "{page_text}"
            );
            let body = page_text
                .split_once("\n\n")
                .unwrap()
                .1
                .rsplit_once("\n\n")
                .unwrap()
                .0;
            assert!(body.chars().count() <= DIALOG_PAGE_CHARS);
            rebuilt.push_str(body);
        }
        assert_eq!(rebuilt, prompt);
        assert!(shown[0].contains("continue reading the exact action"));
        assert!(shown[0].contains("Choosing No cancels; nothing is sent."));
        assert!(shown[4].contains("ENDTAIL"));
        assert!(shown[4].contains("Confirm this exact decision (approve)?"));
        assert!(shown[4].contains("Only confirm if you personally requested it."));
        // A short prompt is a single final page.
        let shown = std::cell::RefCell::new(Vec::new());
        assert!(confirm_dialog_pages(
            "short prompt",
            "reject",
            |page_text| {
                shown.borrow_mut().push(page_text.to_string());
                true
            }
        ));
        let shown = shown.into_inner();
        assert_eq!(shown.len(), 1);
        assert!(shown[0].contains("(page 1 of 1)"));
        assert!(shown[0].contains("Confirm this exact decision (reject)?"));
    }

    #[test]
    fn confirm_dialog_pages_any_no_cancels_and_stops() {
        let prompt = "z".repeat(5000);
        // No on a continue-reading page: remaining pages never shown.
        let answers = std::cell::Cell::new(0);
        let confirmed = confirm_dialog_pages(&prompt, "approve", |_| {
            answers.set(answers.get() + 1);
            answers.get() < 2
        });
        assert!(!confirmed);
        assert_eq!(answers.get(), 2);
        // No on the final page after reading everything still cancels.
        let answers = std::cell::Cell::new(0);
        let confirmed = confirm_dialog_pages(&prompt, "approve", |page_text| {
            answers.set(answers.get() + 1);
            !page_text.contains("Confirm this exact decision")
        });
        assert!(!confirmed);
        assert_eq!(answers.get(), 5);
    }

    fn plain_prompt(text: &str) -> OwnerPrompt {
        OwnerPrompt {
            text: text.to_string(),
            agent_approval: None,
        }
    }

    fn agent_prompt() -> OwnerPrompt {
        let detail = validate(&detail_json()).expect("valid detail");
        OwnerPrompt {
            text: render_agent_approval_detail(&detail, "Decision: approve"),
            agent_approval: Some((detail, vec!["awaiting_approval"])),
        }
    }

    #[test]
    fn verify_owner_confirmation_accepts_identical_fresh_state() {
        let shown = agent_prompt();
        let fresh = shown.clone();
        let agent_calls = std::cell::Cell::new(0);
        let result = verify_owner_confirmation(
            &shown,
            "approve",
            |text, decision| text == shown.text && decision == "approve",
            || Ok(true),
            || Some(fresh),
            |detail, expected| {
                agent_calls.set(agent_calls.get() + 1);
                assert_eq!(expected, ["awaiting_approval"]);
                Some(detail.clone())
            },
        );
        assert_eq!(result, Ok(()));
        assert_eq!(agent_calls.get(), 1);
        // Plain (non-agent) prompts never re-fetch an agent detail.
        let shown = plain_prompt("shown text");
        let result = verify_owner_confirmation(
            &shown,
            "review",
            |_, _| true,
            || Ok(true),
            || Some(plain_prompt("shown text")),
            |_, _| panic!("plain prompt must not fetch agent detail"),
        );
        assert_eq!(result, Ok(()));
    }

    #[test]
    fn verify_owner_confirmation_declined_short_circuits() {
        let shown = agent_prompt();
        let result = verify_owner_confirmation(
            &shown,
            "approve",
            |_, _| false,
            || panic!("decline must not check the backend"),
            || panic!("decline must not render a fresh prompt"),
            |_, _| panic!("decline must not fetch agent detail"),
        );
        assert_eq!(
            result,
            Err(
                "owner confirmation declined or unavailable; approval decision not sent"
                    .to_string()
            )
        );
    }

    #[test]
    fn verify_owner_confirmation_backend_restart_refuses_before_fresh_fetch() {
        let shown = agent_prompt();
        // Same-backend mismatch (restarted instance) refuses the send
        // before any fresh state is read from the new instance.
        let result = verify_owner_confirmation(
            &shown,
            "approve",
            |_, _| true,
            || Ok(false),
            || panic!("restart must not render a fresh prompt"),
            |_, _| panic!("restart must not fetch agent detail"),
        );
        assert_eq!(
            result,
            Err("backend restarted during confirmation; decision not sent".to_string())
        );
        // Backend gone entirely: the unavailable error propagates.
        let result = verify_owner_confirmation(
            &shown,
            "approve",
            |_, _| true,
            || Err("control plane unavailable".to_string()),
            || panic!("unavailable must not render a fresh prompt"),
            |_, _| panic!("unavailable must not fetch agent detail"),
        );
        assert_eq!(result, Err("control plane unavailable".to_string()));
    }

    #[test]
    fn verify_owner_confirmation_fresh_prompt_change_refuses() {
        // State changed while the dialog was open (here: the execution
        // status inside the rendered prompt): the fresh prompt differs
        // from the shown one and the decision is never sent. Deleting
        // this comparison must fail this test.
        let shown = plain_prompt("execution exec-1\nstatus: \"awaiting_review\"");
        let result = verify_owner_confirmation(
            &shown,
            "review",
            |_, _| true,
            || Ok(true),
            || Some(plain_prompt("execution exec-1\nstatus: \"failed\"")),
            |_, _| panic!("changed prompt must not fetch agent detail"),
        );
        assert_eq!(
            result,
            Err("decision details changed during confirmation; decision not sent".to_string())
        );
        // Fresh state no longer loadable (decided/consumed meanwhile)
        // refuses with the same verdict.
        let shown = agent_prompt();
        let result = verify_owner_confirmation(
            &shown,
            "approve",
            |_, _| true,
            || Ok(true),
            || None,
            |_, _| panic!("missing fresh prompt must not fetch agent detail"),
        );
        assert_eq!(
            result,
            Err("decision details changed during confirmation; decision not sent".to_string())
        );
    }

    #[test]
    fn verify_owner_confirmation_agent_detail_change_refuses() {
        // Prompt text identical but the persisted agent detail moved
        // (cost settled meanwhile): byte-identical detail is required.
        let shown = agent_prompt();
        let fresh = shown.clone();
        let result = verify_owner_confirmation(
            &shown,
            "approve",
            |_, _| true,
            || Ok(true),
            || Some(fresh),
            |detail, _| {
                let mut changed = detail.clone();
                changed.cost_actual = Some(2.5);
                Some(changed)
            },
        );
        assert_eq!(
            result,
            Err("approval details changed during confirmation; decision not sent".to_string())
        );
        // Detail gone (consumed/cancelled/expired meanwhile) refuses too.
        let fresh = shown.clone();
        let result = verify_owner_confirmation(
            &shown,
            "approve",
            |_, _| true,
            || Ok(true),
            || Some(fresh),
            |_, _| None,
        );
        assert_eq!(
            result,
            Err("approval details changed during confirmation; decision not sent".to_string())
        );
    }

    #[test]
    fn owner_dialog_single_flight_refuses_duplicate_until_released() {
        let mutex = std::sync::Mutex::new(());
        let guard = try_lock_owner_dialog(&mutex).expect("first confirmation acquires");
        // A duplicate invoke while the dialog is open is refused, not
        // stacked -- including one attempted from inside the dialog's
        // own page answers.
        assert_eq!(
            try_lock_owner_dialog(&mutex).map(|_| ()),
            Err("another owner confirmation is already open".to_string())
        );
        let duplicate = std::cell::RefCell::new(None);
        let confirmed = confirm_dialog_pages("prompt", "approve", |_| {
            *duplicate.borrow_mut() = Some(try_lock_owner_dialog(&mutex).map(|_| ()));
            true
        });
        assert!(confirmed);
        assert_eq!(
            duplicate.into_inner(),
            Some(Err("another owner confirmation is already open".to_string()))
        );
        // After the first confirmation completes and releases, a new
        // owner action may proceed (sequential duplicates are fine).
        drop(guard);
        let guard = try_lock_owner_dialog(&mutex).expect("released dialog re-acquires");
        drop(guard);
    }
}
