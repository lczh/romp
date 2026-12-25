//! What a prompt's text is made of: the harness's wrappers taken off it, and who sent it. Each regex of Python's is matched by
//! hand, and quoted where it is (`\s`, `\w` and `re.I` as Python's str patterns read them: romp_views::pystr and pyre).
use crate::{get, obj, s, text, truthy};
use romp_json::Value;
use romp_views::pyre::{ignorecase_eq, is_word, lower};
use romp_views::pystr::{is_space, skip_space, strip};

// Python's own wordings, as kernel.py's constants of these names print them (tests/test_rust_chat_text.py holds them to it).
const FORK_FRAME: &str = "I've split this conversation off from the original at this point. The original keeps going on its own; \
    carry on from here as a separate line of work, and don't pick up its unfinished tasks or background work.";
const SPEND_CEILING_HEAD: &str = "You are spending about $%s an hour right now, far above what I can afford (I set the line at \
    $%s an hour).";
const DEBT_LEAD_DELEGATE: &str = "%s handed you some work a while ago and is still waiting to hear back";
const DEBT_LEAD_ASK: &str = "%s asked you something a while ago and is still waiting on your answer";
const DEBT_ASK_MANY: &str = "Reply to each of them now — short answers are fine. Where one of them doesn't actually need \
    anything from you, say that instead, so they can move on.";
const DEBT_ASK_ONE: &str = "Reply to %s now — a short answer is fine. If they don't actually need anything from you, say that \
    instead, so they can move on.";
const PREVIEW_EXTS: [&str; 7] = ["bmp", "gif", "jpeg", "jpg", "png", "svg", "webp"];

const SCHEDULED: &str = "[SCHEDULED TASK - AUTOMATED FIRING OF A CONFIGURED PROMPT]";
const PREAMBLES: [&str; 2] = ["[SYSTEM NOTIFICATION - NOT USER INPUT]", SCHEDULED];

/// `s.rstrip()`
fn rstrip(s: &str) -> &str {
    s.trim_end_matches(is_space)
}

/// The length of the run of `is` that opens `s`.
fn run(s: &str, is: impl Fn(char) -> bool) -> usize {
    s.find(|c| !is(c)).unwrap_or(s.len())
}

/// What follows `\s+` at the start of `s`.
fn spaced(s: &str) -> Option<&str> {
    Some(skip_space(s)).filter(|r| r.len() < s.len())
}

/// What follows each `<!--\s*NAME:\s*`.
fn markers<'a>(t: &'a str, name: &'a str) -> impl Iterator<Item = &'a str> {
    t.match_indices("<!--").filter_map(move |(i, m)| Some(skip_space(skip_space(&t[i + m.len()..]).strip_prefix(name)?.strip_prefix(':')?)))
}

/// `\s*-->` at the start of `s`.
fn closes(s: &str) -> bool {
    skip_space(s).starts_with("-->")
}

/// kernel._split_reminders: the prompt without its wrapped blocks, and what they say.
pub fn split_reminders(text: &str) -> (String, Vec<String>) {
    const WRAPPERS: [(&str, &str); 2] =
        [("<system-reminder>", "</system-reminder>"), ("<task-notification>", "</task-notification>")];
    let opener = |rest: &str| WRAPPERS.iter().filter_map(|(o, c)| rest.find(o).map(|j| (j, *o, *c))).min_by_key(|x| x.0);
    let Some(mut next) = opener(text) else { return (text.to_string(), Vec::new()) };
    let (mut reminders, mut rest) = (Vec::new(), text);
    let mut prompt = rest[..next.0].to_string();
    loop {
        let (j, open, close) = next;
        rest = &rest[j + open.len()..];
        let k = rest.find(close);
        let said = strip(&rest[..k.unwrap_or(rest.len())]);
        if !said.is_empty() {
            reminders.push(said.to_string());
        }
        let Some(k) = k else { break };              // never closed: it runs to the end
        rest = &rest[k + close.len()..];
        let more = opener(rest);
        seam(&mut prompt, &rest[..more.map_or(rest.len(), |m| m.0)]);
        let Some(m) = more else { break };
        next = m;
    }
    (strip(&prompt).to_string(), reminders)
}

/// The next fragment put after the prompt, the whitespace the block between them sat in made one separator.
fn seam(prompt: &mut String, seg: &str) {
    let (left, right) = (rstrip(prompt).len(), skip_space(seg));
    let (lws, rws) = (&prompt[left..], &seg[..seg.len() - right.len()]);
    let lines = |ws: &str| ws.matches('\n').count();
    let sep = match lines(lws).max(lines(rws)) {
        0 if lws.is_empty() && rws.is_empty() => "",
        0 => " ",
        1 => "\n",
        _ => "\n\n",
    };
    prompt.truncate(left);
    prompt.push_str(sep);
    prompt.push_str(right);
}

/// em.strip_harness_preamble: the text without its preamble, and the preamble. HARNESS_PREAMBLE_PARA_RE: a sentinel, then
/// `[^\n]*(?:\n(?!\s*\n)[^\n]*)*`.
pub fn strip_harness_preamble(text: &str) -> (String, String) {
    let Some(from) = PREAMBLES.iter().filter_map(|p| text.find(p)).min() else { return (text.to_string(), String::new()) };
    let line = |at: usize| text[at..].find('\n').map_or(text.len(), |n| at + n);
    let mut end = line(from);
    while end < text.len() && !text[end + 1..].chars().take_while(|c| is_space(*c)).any(|c| c == '\n') {
        end = line(end + 1);
    }
    let rest = format!("{}\n\n{}", rstrip(&text[..from]), skip_space(&text[end..]));
    (strip(&rest).to_string(), strip(&text[from..end]).to_string())
}

/// `<TAG\b([^>]*)>(.*?)</TAG>`, `re.S`, each match's two groups.
fn blocks<'a>(t: &'a str, tag: &str) -> Vec<(&'a str, &'a str)> {
    let (open, close) = (format!("<{tag}"), format!("</{tag}>"));
    let (mut out, mut rest) = (Vec::new(), t);
    while let Some(i) = rest.find(&open) {
        rest = &rest[i + open.len()..];
        if rest.starts_with(is_word) {
            continue;
        }
        let Some((attrs, body)) = rest.split_once('>') else { break };
        let Some((body, after)) = body.split_once(&close) else { break };
        out.push((attrs, body));
        rest = after;
    }
    out
}

/// `dict(re.findall(r'([CLASS]+)="([^"]*)"', attrs))[key]`, the class being `is`: the last of the name stands.
fn attr<'a>(attrs: &'a str, key: &str, is: impl Fn(char) -> bool + Copy) -> &'a str {
    let (mut got, mut rest) = ("", attrs);
    while let Some(i) = rest.find(is) {
        let n = i + run(&rest[i..], is);
        let name = &rest[i..n];
        rest = &rest[n..];
        if let Some((value, after)) = rest.strip_prefix("=\"").and_then(|r| r.split_once('"')) {
            if name == key {
                got = value;
            }
            rest = after;
        }
    }
    got
}

/// em.parse_teammate_message: `{"id", "summary", "body"}` for each block.
pub fn parse_teammate_message(text: &str) -> Vec<Value> {
    let row = |id: &str, summary: &str, body: &str| obj(vec![("id", s(strip(id))), ("summary", s(strip(summary))), ("body", s(strip(body)))]);
    let own = blocks(text, "teammate-message");
    if !own.is_empty() {
        return own.iter().map(|(a, body)| row(attr(a, "teammate_id", is_word), attr(a, "summary", is_word), body)).collect();
    }
    let wordy = |c: char| is_word(c) || c == '-';
    let sender = |a| Some(attr(a, "from-name", wordy)).filter(|n| !n.is_empty()).unwrap_or_else(|| attr(a, "from", wordy));
    blocks(text, "cross-session-message").iter().map(|(a, body)| row(sender(a), "", body)).collect()
}

/// `_FOLLOWUP_GOAL_RE.search(t)`: `<!--\s*romp-goal-id:\s*([^\s>]+?)\s*-->`
fn followup_goal(t: &str) -> bool {
    markers(t, "romp-goal-id").any(|r| {
        let n = run(r, |c| !is_space(c) && c != '>');
        // the id ends inside its run, at a `-->`, or at the run's end before one
        r[..n].char_indices().skip(1).any(|(i, _)| r[i..].starts_with("-->")) || (n > 0 && closes(&r[n..]))
    })
}

/// kernel._split_followup: (the goal, the body, whether it is one, the whole quote).
pub fn split_followup(text: &str) -> (Option<String>, String, bool, Option<String>) {
    if !followup_goal(text) {
        return (None, text.to_string(), false, None);
    }
    let (mut clean, mut rest) = (String::with_capacity(text.len()), text);      // without each `<!--.*?-->`, `re.S`
    while let Some((before, from)) = rest.split_once("<!--") {
        let Some((_, after)) = from.split_once("-->") else { break };
        clean.push_str(before);
        rest = after;
    }
    clean.push_str(rest);
    let (mut quote, mut body) = (Vec::new(), Some(clean.as_str()));
    while let Some(b) = body {
        let (line, more) = b.split_once('\n').map_or((b, None), |(l, m)| (l, Some(m)));
        let Some(said) = skip_space(line).strip_prefix('>') else { break };
        quote.push(said.strip_prefix(is_space).unwrap_or(said));                // `^\s*>\s?`
        body = more;
    }
    let goal = quote.first().map(|q| strip(q).to_string());
    let context = Some(strip(&quote.join("\n")).to_string()).filter(|c| !c.is_empty());
    (goal, strip(body.unwrap_or("")).to_string(), true, context)
}

/// kernel._strip_fork_opener
pub fn strip_fork_opener(text: &str) -> String {
    text.strip_prefix(FORK_FRAME).map(skip_space).filter(|r| !r.is_empty()).unwrap_or(text).to_string()
}

/// `t.lower()`. A capital sigma is refused: its small letter depends on where in the word it stands.
fn lowered(t: &str) -> Result<String, String> {
    if t.contains('Σ') {
        return Err("a status with a capital sigma".into());
    }
    let mut out = String::with_capacity(t.len());
    for c in t.chars() {
        out.push(lower(c));
        if c == 'İ' {
            out.push('\u{307}');                     // the one letter whose small form is two code points
        }
    }
    Ok(out)
}

/// `WORD\s+"([^"]+)"`, anywhere: the group.
fn quoted<'a>(t: &'a str, word: &str) -> Option<&'a str> {
    t.match_indices(word).find_map(|(i, w)| {
        let (name, _) = spaced(&t[i + w.len()..])?.strip_prefix('"')?.split_once('"')?;
        (!name.is_empty()).then_some(name)
    })
}

/// `re.sub(r"\s+(?:came to rest|completed).*$", "", t).strip()`, for a stripped text.
fn unfinished(t: &str) -> &str {
    let mut at = 0;
    while let Some(i) = t[at..].find(is_space).map(|i| at + i) {
        let word = skip_space(&t[i..]);
        let ends = ["came to rest", "completed"].iter().any(|w| word.strip_prefix(w).is_some_and(|r| !r.contains('\n')));
        if ends {
            return &t[..i];
        }
        at = t.len() - word.len();
    }
    t
}

/// em.injected_source: null for none. `author` is a name, a peer's dict or null.
pub fn injected_source(author: &Value, origin: &Value, reminders: &[String], preamble: &str) -> Result<Value, String> {
    let from = text(author);
    if matches!(from, Some("human" | "romp")) || matches!(author, Value::Object(_)) {
        return Ok(Value::Null);
    }
    let (kind, sub) = (get(origin, "kind"), text(get(origin, "subkind")));
    let notified = text(kind) == Some("task-notification");
    let or = |keys: &[&str], word: &str| keys.iter().map(|k| get(origin, k)).find(|v| truthy(v)).cloned().unwrap_or_else(|| s(word));
    let peer = |name: Value, subagent: bool| Ok(obj(vec![("kind", s("peer")), ("name", name), ("subagent", Value::Bool(subagent))]));
    let system = |label: &str| Ok(obj(vec![("kind", s("system")), ("label", s(label))]));
    let task = |kind: &str, name: &str, status: &str| Ok(obj(vec![("kind", s(kind)), ("name", s(name)), ("status", s(status))]));
    if text(kind) == Some("peer") || (notified && sub == Some("peer-send-message")) {
        return peer(or(&["name", "from"], "another session"), truthy(get(origin, "senderTaskId")));
    }
    if from == Some("system") || *author == Value::Null || notified {
        for r in reminders {
            // em._parse_task_notification's field
            let field = |open: &str, close: &str| r.split_once(open).and_then(|(_, b)| b.split_once(close)).map_or("", |(b, _)| strip(b));
            let summary = field("<summary>", "</summary>");
            if summary.is_empty() && !r.contains("<task-id>") {
                continue;
            }
            let status = Some(field("<status>", "</status>")).filter(|t| !t.is_empty()).unwrap_or("completed");
            let status = lowered(status)?;
            if let Some(name) = quoted(summary, "Agent") {
                return task("subagent", name, &status);
            }
            let name = quoted(summary, "Background command").unwrap_or_else(|| unfinished(summary));
            return task("task", if name.is_empty() { "task" } else { name }, &status);
        }
    }
    match text(kind) {
        Some("task-notification") if sub == Some("scheduled-trigger") => return system("Scheduled task"),
        Some("task-notification") => return task("task", "background task", ""),
        Some("coordinator") => return peer(s("the coordinating session"), false),
        Some("channel") => return peer(or(&["server"], "a channel"), false),
        Some("auto-continuation") => return system("Automatic continuation"),
        Some("observer" | "observer-activity") => return system("Observer report"),
        Some("" | "human") => {}
        Some(k) => return system(&k.replace('-', " ")),
        None if truthy(kind) => return Err("an origin's kind that is no text".into()),
        None => {}
    }
    if from == Some("system") {
        return system("System reminder");
    }
    if skip_space(preamble).starts_with(SCHEDULED) {
        return system("Scheduled task");
    }
    Ok(Value::Null)
}

/// kernel._spend_ceiling_parse: SPEND_CEILING_RE's two figures, each `[0-9][0-9,]*`.
fn spend_figures(t: &str) -> Option<[&str; 2]> {
    let mut parts = SPEND_CEILING_HEAD.split("%s");
    let mut rest = skip_space(t).strip_prefix(parts.next()?)?;
    let mut figure = || {
        let (n, after) = rest.split_at(run(rest, |c| c.is_ascii_digit() || c == ','));
        rest = after.strip_prefix(parts.next()?)?;
        n.starts_with(|c: char| c.is_ascii_digit()).then_some(n)
    };
    Some([figure()?, figure()?])
}

/// `TEMPLATE` at the start of `t` with a `\S+` for its `%s`: the name, and what follows.
fn named<'a>(t: &'a str, template: &str) -> Option<(&'a str, &'a str)> {
    let (a, b) = template.split_once("%s")?;
    let t = t.strip_prefix(a)?;
    let (name, rest) = t.split_at(run(t, |c| !is_space(c)));
    Some((name, rest.strip_prefix(b)?)).filter(|_| !name.is_empty())
}

/// kernel._debt_reminder_parse
fn debt_names(t: &str) -> Option<Vec<&str>> {
    let mut names = Vec::new();
    for para in strip(t).split("\n\n") {
        if !names.is_empty() && (para == DEBT_ASK_MANY || named(para, DEBT_ASK_ONE).is_some_and(|(_, r)| r.is_empty())) {
            return Some(names);
        }
        let lead = |l: &str| named(para, l).filter(|(_, r)| r.starts_with(":\n> ") || r.starts_with('.'));
        names.push([DEBT_LEAD_DELEGATE, DEBT_LEAD_ASK].into_iter().find_map(lead)?.0);
    }
    None
}

/// `ROMP_GIST_RE.search(t)`, group 1: `<!--\s*romp-gist:\s*(.*?)\s*-->`, all on one line.
fn gist_marker(t: &str) -> Option<&str> {
    markers(t, "romp-gist").find_map(|r| r.split_once("-->").map(|(g, _)| rstrip(g)).filter(|g| !g.contains('\n')))
}

/// kernel._romp_system_gist. Nothing is refused.
pub fn romp_system_gist(text: &str) -> Result<Option<String>, String> {
    if let Some(g) = gist_marker(text) {
        return Ok(Some(g.to_string()));
    }
    if let Some([rate, ceiling]) = spend_figures(text) {
        return Ok(Some(format!("Spend guard told it to stop: about ${rate} an hour, over the ${ceiling} an hour ceiling")));
    }
    Ok(debt_names(text).map(|names| {
        let who = match names.split_last() {
            Some((last, first)) if !first.is_empty() => format!("{} and {last}", first.join(", ")),
            _ => names.concat(),
        };
        format!("Reminded it to reply to {who}")
    }))
}

/// Whether kernel._spend_ceiling_parse finds the spend guard's message.
pub fn spend_ceiling(text: &str) -> bool {
    spend_figures(text).is_some()
}

/// sb.echo_text_key, for a text.
pub fn echo_text_key(text: &str) -> String {
    strip(text).to_string()
}

/// em.MSG_TAG_RE's first group: `<!--\s*romp-tag:\s*([A-Za-z0-9][A-Za-z0-9-]{0,23})\s*-->`
pub fn msg_tag(text: &str) -> Option<String> {
    markers(text, "romp-tag").find_map(|r| {
        if !r.starts_with(|c: char| c.is_ascii_alphanumeric()) {
            return None;
        }
        let most = run(r, |c| c.is_ascii_alphanumeric() || c == '-').min(24);
        (1..=most).find(|n| closes(&r[*n..])).map(|n| r[..n].to_string())       // one length at most closes
    })
}

/// `_HOOK_NOTICE_RE` at the start of `s`, past its `\b`: `[A-Za-z][A-Za-z]+\s+\[[^\]]+\]\s+completed successfully`. What follows.
fn hook_notice(s: &str) -> Option<&str> {
    let n = run(s, |c| c.is_ascii_alphabetic());
    let (path, rest) = spaced(&s[n..]).filter(|_| n > 1)?.strip_prefix('[')?.split_once(']')?;
    spaced(rest).filter(|_| !path.is_empty())?.strip_prefix("completed successfully")
}

/// kernel._strip_hook_notices
pub fn strip_hook_notices(text: &str) -> String {
    let (mut kept, mut from, mut at) = (String::with_capacity(text.len()), 0, 0);
    while let Some(i) = text[at..].find(is_word).map(|i| at + i) {
        // a word's first character is where a `\b` stands
        if let Some(rest) = hook_notice(&text[i..]) {
            kept.push_str(&text[from..i]);
            from = text.len() - rest.len();
            at = from;
        } else {
            at = i;
        }
        at += run(&text[at..], is_word);
    }
    kept.push_str(&text[from..]);
    kept.split(is_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")
}

/// `_PREVIEW_IMG_RE`'s group at the start of `s`, past its delimiter: `(?:~/|/)[^\s'"`()]+\.(?:EXTS)\b`, `re.I`.
fn image_path(s: &str) -> Option<&str> {
    let root = s.len() - s.strip_prefix("~/").or_else(|| s.strip_prefix('/'))?.len();
    let s = &s[..root + run(&s[root..], |c| !is_space(c) && !"'\"`()".contains(c))];
    let end = |dot: usize| {
        PREVIEW_EXTS.iter().find_map(|ext| {
            let mut it = s[dot + 1..].chars();
            let all = ext.chars().all(|p| it.next().is_some_and(|c| ignorecase_eq(p, c)));
            (all && !it.as_str().starts_with(is_word)).then(|| s.len() - it.as_str().len())
        })
    };
    // the last dot an extension follows, with a character at least between it and the root
    s.rmatch_indices('.').take_while(|(dot, _)| *dot > root).find_map(|(dot, _)| end(dot)).map(|e| &s[..e])
}

/// kernel._user_images. Refused: a source that is no dict, and a path, data or media type that is no text.
pub fn user_images(blocks: &[Value], text: &str, human: bool) -> Result<Vec<Value>, String> {
    let word = |v: &Value| crate::text(v).map(str::to_string).ok_or_else(|| "an image's source that is no text".to_string());
    let by_path = |p: &str| obj(vec![("src", s(&format!("path:{p}"))), ("path", s(p))]);
    let mut imgs = Vec::new();
    for b in blocks.iter().filter(|b| crate::text(get(b, "type")) == Some("image")) {
        let source = get(b, "source");
        if truthy(source) && !matches!(source, Value::Object(_)) {
            return Err("an image's source that is no dict".into());
        }
        let (data, path, media) = (get(source, "data"), get(source, "path"), get(source, "media_type"));
        if crate::text(get(source, "type")) == Some("base64") && truthy(data) {
            let media = if truthy(media) { word(media)? } else { "image/png".into() };
            imgs.push(obj(vec![("src", Value::Str(format!("data:{media};base64,{}", word(data)?)))]));
        } else if truthy(path) {
            imgs.push(by_path(&word(path)?));
        }
    }
    if !human || !imgs.is_empty() {
        return Ok(imgs);
    }
    let (mut at, mut paths): (usize, Vec<&str>) = (0, Vec::new());
    while paths.len() < 4 && at < text.len() {
        // `(?:^|[\s'"`(])`: the text's start, else a delimiter
        let start = if at == 0 && image_path(text).is_some() { Some(0) } else { None };
        let delimiter = |c: char| is_space(c) || "'\"`(".contains(c);
        let past = || text[at..].char_indices().find(|(_, c)| delimiter(*c)).map(|(i, c)| at + i + c.len_utf8());
        let Some(p) = start.or_else(past) else { break };
        at = p;
        if let Some(path) = image_path(&text[p..]) {
            at += path.len();
            if !paths.contains(&path) {
                paths.push(path);
            }
        }
    }
    Ok(paths.into_iter().map(by_path).collect())
}
