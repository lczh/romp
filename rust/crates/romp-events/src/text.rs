//! event_model's text matchers, each a hand-written match of the Python regex its comment quotes (`\s`, `\w` and `re.I` as
//! Python's str patterns read them: romp_views::pystr and pyre).

use romp_json::Value;
use romp_views::pyre::{ignorecase_eq, is_word};
use romp_views::pystr::{is_space, skip_space, strip};

/// `\b` after a word character: the text ends or a non-word character follows.
fn bounded(rest: &str) -> bool {
    !rest.chars().next().is_some_and(is_word)
}

/// `s` after the literal `lit` under `re.I`.
fn after_nocase<'a>(s: &'a str, lit: &str) -> Option<&'a str> {
    let mut it = s.chars();
    for p in lit.chars() {
        if !ignorecase_eq(p, it.next()?) {
            return None;
        }
    }
    Some(it.as_str())
}

/// The rest of `s` after the first `cap` code points, when it has more.
fn cut(s: &str, cap: usize) -> Option<&str> {
    s.char_indices().nth(cap).map(|(i, _)| &s[..i])
}

/// `s[:cap]`.
pub fn capped(s: &str, cap: usize) -> &str {
    cut(s, cap).unwrap_or(s)
}

/// `s[:cap] + (note if len(s) > cap else "")`.
pub fn capped_with(s: &str, cap: usize, note: &str) -> String {
    match cut(s, cap) {
        Some(head) => format!("{head}{note}"),
        None => s.to_string(),
    }
}

/// `^\s*(?:\[SYSTEM NOTIFICATION - NOT USER INPUT\]|<(?:task-notification|system-reminder)\b)`
pub fn system_wrapper(t: &str) -> bool {
    let s = skip_space(t);
    s.starts_with("[SYSTEM NOTIFICATION - NOT USER INPUT]")
        || ["<task-notification", "<system-reminder"].iter().any(|p| s.strip_prefix(p).is_some_and(bounded))
}

/// `^\s*(?:<\w+>\s*)?(?:(?:Another Claude session|A peer session) sent a message(?: while you were working)?:|
/// <cross-session-message\b)`, `re.I`
pub fn teammate(t: &str) -> bool {
    let body = |s: &str| {
        ["Another Claude session", "A peer session"].iter().any(|who| {
            let said = after_nocase(s, who).and_then(|r| after_nocase(r, " sent a message"));
            said.is_some_and(|r| {
                r.starts_with(':') || after_nocase(r, " while you were working").is_some_and(|r| r.starts_with(':'))
            })
        }) || after_nocase(s, "<cross-session-message").is_some_and(bounded)
    };
    let s = skip_space(t);
    let wrapped = s.strip_prefix('<').and_then(|r| {
        let end = r.find(|c| !is_word(c))?;
        (end > 0).then(|| r[end..].strip_prefix('>')).flatten()
    });
    wrapped.is_some_and(|r| body(skip_space(r))) || body(s)
}

/// `<!--\s*romp-auto\s*-->`, anywhere.
pub fn auto(t: &str) -> bool {
    comments(t).any(|r| r.strip_prefix("romp-auto").is_some_and(|r| skip_space(r).starts_with("-->")))
}

/// em.postal_mids: the mail a message's content carries, in order.
pub fn mids(content: &Value) -> Vec<String> {
    let mut out = Vec::new();
    match content {
        Value::Str(t) => ids(t, &mut out),
        Value::Array(blocks) => blocks.iter().filter_map(|b| if let Value::Object(o) = b { Some(o) } else { None }).for_each(|b| {
            let part = |k: &str| b.iter().find(|(n, _)| n == k).map(|(_, v)| v);
            match (part("type"), part("text"), part("content")) {
                (Some(Value::Str(ty)), Some(Value::Str(t)), _) if ty == "text" => ids(t, &mut out),
                (Some(Value::Str(ty)), _, Some(Value::Str(t))) if ty == "tool_result" => ids(t, &mut out),
                (Some(Value::Str(ty)), _, Some(v)) if ty == "tool_result" => encoded(v, &mut out),
                _ => {}
            }
        }),
        Value::Object(_) => return mids(&Value::Array(vec![content.clone()])),
        _ => {}
    }
    out
}

/// The tool calls of a message's content as jd._unit_text names them, `Edit(src/main.rs)`: the name and jd._tool_arg's one argument.
/// None for an argument whose str() is not ported.
pub fn tool_labels(content: &Value) -> Vec<Option<String>> {
    let Value::Array(blocks) = content else { return Vec::new() };
    let mut out = Vec::new();
    for b in blocks {
        let Value::Object(b) = b else { continue };
        let part = |k: &str| b.iter().find(|(n, _)| n == k).map(|(_, v)| v);
        if !matches!(part("type"), Some(Value::Str(t)) if t == "tool_use") {
            continue;
        }
        let name = match part("name") {
            Some(Value::Str(n)) if !n.is_empty() => n,
            None | Some(Value::Null | Value::Bool(false) | Value::Int(0) | Value::Str(_)) => continue,
            Some(_) => {
                out.push(None);
                continue;
            }
        };
        let input: &[(String, Value)] = if let Some(Value::Object(i)) = part("input") { i } else { &[] };
        // `str(inp.get(a) or inp.get(b) or "")`
        let first = |keys: &[&str]| -> Option<String> {
            for k in keys {
                match input.iter().find(|(n, _)| n == k).map(|(_, v)| v) {
                    Some(Value::Str(t)) if !t.is_empty() => return Some(t.clone()),
                    Some(Value::Int(n)) if *n != 0 => return Some(n.to_string()),
                    Some(Value::Bool(true)) => return Some("True".into()),
                    None | Some(Value::Null | Value::Bool(false) | Value::Int(0) | Value::Str(_)) => {}
                    Some(Value::Array(a)) if a.is_empty() => {}
                    Some(Value::Object(o)) if o.is_empty() => {}
                    Some(Value::Float(f)) if *f == 0.0 => {}
                    Some(_) => return None,
                }
            }
            Some(String::new())
        };
        let cut = |t: String, n: usize| t.char_indices().nth(n).map_or(t.clone(), |(i, _)| t[..i].to_string());
        let arg = match name.as_str() {
            "Edit" | "Write" | "Read" | "NotebookEdit" => first(&["file_path", "notebook_path"]).map(|p| {
                let parts: Vec<&str> = p.split('/').filter(|x| !x.is_empty()).collect();
                parts[parts.len().saturating_sub(2)..].join("/")
            }),
            "Bash" => first(&["description", "command"]).map(|t| cut(t, 60)),
            "Grep" | "Glob" => first(&["pattern"]).map(|t| cut(t, 40)),
            _ => Some(String::new()),
        };
        out.push(arg.map(|a| if a.is_empty() { name.clone() } else { format!("{name}({a})") }));
    }
    out
}

/// em._encoded_mids: over the strings as JSON writes them.
fn encoded(v: &Value, out: &mut Vec<String>) {
    let mut one = |t: &str| {
        if t.contains("romp-msg-id") {
            ids(&romp_json::dumps(&Value::Str(t.to_string())), out);
        }
    };
    match v {
        Value::Str(t) => one(t),
        Value::Array(a) => a.iter().for_each(|x| encoded(x, out)),
        Value::Object(o) => {
            for (k, x) in o {
                if k.contains("romp-msg-id") {
                    ids(&romp_json::dumps(&Value::Str(k.clone())), out);
                }
                encoded(x, out);
            }
        }
        _ => {}
    }
}

/// `POSTAL_RE.findall`.
fn ids(t: &str, out: &mut Vec<String>) {
    let mut rest = t;
    while let Some(at) = rest.find("<!--") {
        rest = &rest[at + 4..];
        let Some(r) = skip_space(rest).strip_prefix("romp-msg-id:").map(skip_space) else { continue };
        let word = r.find(is_space).unwrap_or(r.len());
        // the shortest word a closing mark follows, right away or past the space after the whole of it
        let end = r.char_indices().skip(1).map(|(i, _)| i).take_while(|i| *i < word).find(|i| r[*i..].starts_with("-->"));
        let Some(end) = end.or_else(|| (word > 0 && skip_space(&r[word..]).starts_with("-->")).then_some(word)) else { continue };
        out.push(r[..end].to_string());
        rest = &skip_space(&r[end..])[3..];
    }
}

/// `<!--\s*romp-msg-id:\s*(\S+?)\s*-->`, anywhere.
pub fn postal(t: &str) -> bool {
    comments(t).any(|r| {
        let Some(r) = r.strip_prefix("romp-msg-id:").map(skip_space) else { return false };
        let run = r.find(is_space).unwrap_or(r.len());
        // the id ends inside the run of non-spaces, at a `-->`, or at the run's end before one
        r[..run].char_indices().skip(1).any(|(i, _)| r[i..].starts_with("-->"))
            || (run > 0 && skip_space(&r[run..]).starts_with("-->"))
    })
}

/// What follows each `<!--\s*`.
fn comments(t: &str) -> impl Iterator<Item = &str> {
    t.match_indices("<!--").map(|(i, m)| skip_space(&t[i + m.len()..]))
}

/// `^\s*<(?:command-(?:name|message|args|contents)|local-command-(?:stdout|stderr|caveat))>`
pub fn command_wrap(t: &str) -> bool {
    const TAGS: [&str; 7] = [
        "<command-name>",
        "<command-message>",
        "<command-args>",
        "<command-contents>",
        "<local-command-stdout>",
        "<local-command-stderr>",
        "<local-command-caveat>",
    ];
    let s = skip_space(t);
    TAGS.iter().any(|p| s.starts_with(p))
}

/// `<command-name>([^<]*)</command-name>` at the start of `s`.
fn name_tag(s: &str) -> Option<&str> {
    let body = s.strip_prefix("<command-name>")?;
    let end = body.find('<')?;
    body[end..].starts_with("</command-name>").then(|| &body[..end])
}

/// `COMMAND_NAME_ANY_RE.search(t)`, group 1.
pub fn command_name_any(t: &str) -> Option<&str> {
    t.match_indices("<command-name>").find_map(|(i, _)| name_tag(&t[i..]))
}

/// `COMMAND_NAME_RE.match(t) or (COMMAND_NAME_ANY_RE.search(t) if CMD_WRAP_RE.match(t) else None)`, group 1.
pub fn command_name(t: &str) -> Option<&str> {
    name_tag(skip_space(t)).or_else(|| if command_wrap(t) { command_name_any(t) } else { None })
}

/// A command's name as the atom carries it: stripped, `/?` when empty, a leading slash added when it has none.
pub fn slashed(name: &str) -> String {
    match strip(name) {
        "" => "/?".into(),
        n if n.starts_with('/') => n.into(),
        n => format!("/{n}"),
    }
}

/// The text between the first `open` and the first `close` after it.
fn between<'a>(t: &'a str, open: &str, close: &str) -> Option<&'a str> {
    let body = &t[t.find(open)? + open.len()..];
    Some(&body[..body.find(close)?])
}

/// `<command-args>([\s\S]*?)</command-args>`, group 1.
pub fn command_args(t: &str) -> Option<&str> {
    between(t, "<command-args>", "</command-args>")
}

/// `LOCAL_STDOUT_RE.match(t)`, group 1.
pub fn local_stdout(t: &str) -> Option<&str> {
    leading(t, "<local-command-stdout>", "</local-command-stdout>")
}

fn leading<'a>(t: &'a str, open: &str, close: &str) -> Option<&'a str> {
    let s = skip_space(t);
    if s.starts_with(open) { between(s, open, close) } else { None }
}

/// `local_command_output(t)`, group 1.
pub fn command_output(t: &str) -> Option<&str> {
    local_stdout(t).or_else(|| leading(t, "<local-command-stderr>", "</local-command-stderr>"))
}

/// `is_skill_load_wrapper(t)`.
pub fn skill_load_wrapper(t: &str) -> bool {
    command_wrap(t)
        && t.contains("<skill-format>")
        && command_args(t).is_none()
        && command_name_any(t).is_some_and(|n| !strip(n).starts_with('/'))
}

/// `^\s*Base directory for this skill:`
pub fn skill_content(t: &str) -> bool {
    skip_space(t).starts_with("Base directory for this skill:")
}

/// `^\[Image:[^\]]*\]$` over a stripped text.
pub fn image_echo(t: &str) -> bool {
    t.starts_with("[Image:") && t.find(']') == Some(t.len() - 1)
}

/// `strip_ansi(s)`: without each `\x1b\[[0-9;?]*[ -/]*[@-~]`.
pub fn strip_ansi(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find("\x1b[") {
        let b = &rest.as_bytes()[i + 2..];
        let n = b.iter().take_while(|c| matches!(c, b'0'..=b'9' | b';' | b'?')).count();
        let n = n + b[n..].iter().take_while(|c| matches!(c, b' '..=b'/')).count();
        if b.get(n).is_some_and(|c| matches!(c, b'@'..=b'~')) {
            out.push_str(&rest[..i]);
            rest = &rest[i + 2 + n + 1..];
        } else {
            out.push_str(&rest[..i + 1]);
            rest = &rest[i + 1..];
        }
    }
    out.push_str(rest);
    out
}
