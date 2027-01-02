use serde_json::Value;

pub(super) const REDACTED_PLACEHOLDER: &str = "<redacted>";
const REDACTED_PATH_PLACEHOLDER: &str = "<path>";

fn is_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'+' | b'/' | b'=')
}

fn is_path_char(b: u8) -> bool {
    !b.is_ascii_whitespace()
        && !matches!(
            b,
            b'"' | b'\'' | b'`' | b',' | b';' | b')' | b']' | b'}' | b'<' | b'>'
        )
}

fn redact_bearer_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let lower = input.to_ascii_lowercase();
    let lower_bytes = lower.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 7 <= lower_bytes.len() && &lower_bytes[i..i + 7] == b"bearer " {
            let boundary_ok = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
            if boundary_ok {
                out.push_str("Bearer ");
                let mut j = i + 7;
                while j < bytes.len() && bytes[j] == b' ' {
                    j += 1;
                }
                let start = j;
                while j < bytes.len() && is_token_char(bytes[j]) {
                    j += 1;
                }
                if j > start {
                    out.push_str(REDACTED_PLACEHOLDER);
                    i = j;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_cookie_headers(input: &str) -> String {
    let mut lines: Vec<String> = Vec::new();
    for line in input.split('\n') {
        let lower = line.to_ascii_lowercase();
        let mut rewritten = line.to_string();
        for marker in ["set-cookie:", "cookie:"] {
            if let Some(pos) = lower.find(marker) {
                let boundary_ok = pos == 0 || !lower.as_bytes()[pos - 1].is_ascii_alphanumeric();
                if boundary_ok {
                    let prefix = &line[..pos + marker.len()];
                    rewritten = format!("{prefix} {REDACTED_PLACEHOLDER}");
                    break;
                }
            }
        }
        lines.push(rewritten);
    }
    lines.join("\n")
}

fn redact_prefixed_keys(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        let boundary_ok = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
        if boundary_ok {
            let matched_prefix = if i + 3 <= bytes.len() && &bytes[i..i + 3] == b"sk-" {
                Some(3usize)
            } else if i + 4 <= bytes.len() && &bytes[i..i + 4] == b"AIza" {
                Some(4usize)
            } else {
                None
            };
            if let Some(plen) = matched_prefix {
                let mut j = i + plen;
                while j < bytes.len() && is_token_char(bytes[j]) {
                    j += 1;
                }
                if j >= i + plen + 6 {
                    out.push_str(REDACTED_PLACEHOLDER);
                    i = j;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_absolute_paths(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        let boundary_ok = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();

        // Windows drive paths: C:\... or D:/...
        if boundary_ok
            && i + 3 <= bytes.len()
            && bytes[i].is_ascii_alphabetic()
            && bytes[i + 1] == b':'
            && (bytes[i + 2] == b'\\' || bytes[i + 2] == b'/')
        {
            let mut j = i + 3;
            while j < bytes.len() && is_path_char(bytes[j]) {
                j += 1;
            }
            out.push_str(REDACTED_PATH_PLACEHOLDER);
            i = j;
            continue;
        }

        // UNC paths: \\server\share...
        if boundary_ok
            && i + 3 <= bytes.len()
            && bytes[i] == b'\\'
            && bytes[i + 1] == b'\\'
            && bytes[i + 2].is_ascii_alphanumeric()
        {
            let mut j = i + 2;
            while j < bytes.len() && is_path_char(bytes[j]) {
                j += 1;
            }
            out.push_str(REDACTED_PATH_PLACEHOLDER);
            i = j;
            continue;
        }

        // Unix absolute paths under common host roots
        if boundary_ok && bytes[i] == b'/' {
            let rest = &input[i..];
            let unix_roots = [
                "/home/", "/Users/", "/etc/", "/var/", "/tmp/", "/opt/", "/root/", "/mnt/",
            ];
            if unix_roots.iter().any(|root| rest.starts_with(root)) {
                let mut j = i + 1;
                while j < bytes.len() && is_path_char(bytes[j]) {
                    j += 1;
                }
                out.push_str(REDACTED_PATH_PLACEHOLDER);
                i = j;
                continue;
            }
        }

        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Strictly sanitizes error messages and logs before they can reach frontend UI or logs:
/// strips active Bearer tokens, `Bearer ...`, `sk-...`/`AIza...`, Cookie headers, and host paths.
pub fn redact_sensitive_text(text: &str, active_tokens: &[&str]) -> String {
    let mut sanitized = text.to_string();
    for token in active_tokens {
        if !token.is_empty() {
            sanitized = sanitized.replace(token, REDACTED_PLACEHOLDER);
        }
    }
    sanitized = redact_bearer_tokens(&sanitized);
    sanitized = redact_cookie_headers(&sanitized);
    sanitized = redact_prefixed_keys(&sanitized);
    sanitized = redact_absolute_paths(&sanitized);
    sanitized
}

/// Recursively sanitizes all string keys & values inside a JSON value.
pub fn redact_json_value(value: Value, active_tokens: &[&str]) -> Value {
    match value {
        Value::String(s) => Value::String(redact_sensitive_text(&s, active_tokens)),
        Value::Array(items) => Value::Array(
            items
                .into_iter()
                .map(|item| redact_json_value(item, active_tokens))
                .collect(),
        ),
        Value::Object(map) => {
            let mut next = serde_json::Map::with_capacity(map.len());
            for (k, v) in map {
                next.insert(
                    redact_sensitive_text(&k, active_tokens),
                    redact_json_value(v, active_tokens),
                );
            }
            Value::Object(next)
        }
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redact_sensitive_text_strips_tokens_keys_cookies_and_paths() {
        let active = "my_super_secret_bridge_token_12345";
        let raw = format!(
            "Error calling http://127.0.0.1:9999 with Authorization: Bearer {active}, key sk-proj1234567890, gemini AIzaSyAbCdEf12345678, file D:\\Desktop\\code\\GeminiChatRobot\\ChatRobot\\runtime\\desktop_bridge.json and /home/user/.env\nCookie: SESSDATA=secret123; bili_jct=xyz"
        );
        let cleaned = redact_sensitive_text(&raw, &[active]);
        assert!(!cleaned.contains(active));
        assert!(!cleaned.contains("sk-proj1234567890"));
        assert!(!cleaned.contains("AIzaSyAbCdEf12345678"));
        assert!(!cleaned.contains("SESSDATA"));
        assert!(!cleaned.contains("GeminiChatRobot"));
        assert!(!cleaned.contains("/home/user/.env"));
        assert!(cleaned.contains("Bearer <redacted>"));
        assert!(cleaned.contains("<path>"));
    }
}
