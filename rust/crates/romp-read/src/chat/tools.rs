//! The rows of tool calls, and what is stamped on a list of rows once it is whole.
//! Err: Python raises there, or answers in a way not ported (`str()` of a list or a dict, a number past i64, an odd timestamp). What
//! was stamped before an Err stays on the rows, so they are not to be used.
use crate::{get, int, list, obj, put, s, sorted, text, truthy};
use romp_events::pytime::parse_z;
use romp_json::{Value, dumps};
use romp_views::pystr::{is_space, strip};
use romp_views::record::Num;
use romp_views::sha1;
use std::collections::{BTreeSet, HashMap};

/// kernel.INTR_RESTART_SIG, kernel.INTR_CRASH_SIG
const INTR_RESTART_SIG: &str = "kernel restarted and cut";
const INTR_CRASH_SIG: &str = "died mid-turn";

/// kernel._OVERLAY_KINDS
const OVERLAY_KINDS: [&str; 7] = ["todo", "compacting", "clearing", "reconnecting", "retrying", "queued", "apiError"];

/// `d[k]`, where a null is not a missing key.
fn at<'a>(d: &'a Value, k: &str) -> Option<&'a Value> {
    if let Value::Object(o) = d { o.iter().find(|(n, _)| n == k).map(|(_, v)| v) } else { None }
}

/// `d.get` raises on what is no dict.
fn dict(v: &Value) -> Result<&Value, String> {
    if matches!(v, Value::Object(_)) { Ok(v) } else { Err("no dict where one is read".into()) }
}

/// The dicts of `v or []`. A text or a dict yields texts, which have no `get`.
fn dicts(v: &Value) -> Result<&[Value], String> {
    match v {
        Value::Array(a) if a.iter().all(|x| matches!(x, Value::Object(_))) => Ok(a),
        v if !truthy(v) => Ok(&[]),
        _ => Err("no list of dicts where one is read".into()),
    }
}

/// `str(v)`
fn py_str(v: &Value) -> Result<String, String> {
    Ok(match v {
        Value::Str(t) => t.clone(),
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        Value::Float(f) if f.is_nan() => "nan".into(),
        Value::Float(f) if f.is_infinite() => if *f > 0.0 { "inf" } else { "-inf" }.into(),
        Value::Int(_) | Value::BigInt(_) | Value::Float(_) => dumps(v),
        Value::Array(_) | Value::Object(_) => return Err("the str() of a list or a dict".into()),
    })
}

/// `str(v or "")`
fn str_or(v: &Value) -> Result<String, String> {
    if truthy(v) { py_str(v) } else { Ok(String::new()) }
}

/// `v or ""`, for what must be a text.
fn text_or(v: &Value) -> Result<&str, String> {
    match v {
        Value::Str(t) => Ok(t),
        v if !truthy(v) => Ok(""),
        _ => Err("no text where one is read".into()),
    }
}

/// `v or ""`, as it is.
fn or_empty(v: &Value) -> Value {
    if truthy(v) { v.clone() } else { s("") }
}

/// `str.splitlines()`
fn splitlines(t: &str) -> Vec<&str> {
    let (mut out, mut from) = (Vec::new(), 0);
    let mut it = t.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        if matches!(c, '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}') {
            out.push(&t[from..i]);
            from = i + c.len_utf8();
            if c == '\r' && it.next_if(|n| n.1 == '\n').is_some() {
                from += 1;
            }
        }
    }
    if from < t.len() {
        out.push(&t[from..]);
    }
    out
}

/// kernel.iso: "" for a time it cannot write.
pub fn iso(t: Num) -> String {
    let secs = match t {
        Num::Int(i) => i,
        // fromtimestamp rounds to the microsecond, half to even, before the fraction is dropped
        Num::Float(f) if f.is_finite() && f.abs() < 1e15 => {
            let us = (f.fract() * 1e6).round_ties_even();
            f.trunc() as i64 + if us >= 1e6 { 1 } else if us < 0.0 { -1 } else { 0 }
        }
        Num::Float(_) => return String::new(),
    };
    if !(-62_135_596_800..=253_402_300_799).contains(&secs) {
        return String::new(); // datetime holds the years 1 to 9999
    }
    let (days, sec) = (secs.div_euclid(86400), secs.rem_euclid(86400));
    // Howard Hinnant's civil calendar, the way back from pytime's
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let (d, m) = (doy - (153 * mp + 2) / 5 + 1, if mp < 10 { mp + 3 } else { mp - 9 });
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", sec / 3600, sec / 60 % 60, sec % 60)
}

/// `kernel._SEND_TOOL_RE.search(name)`: its `$` also stands before a last newline.
fn send_tool(name: &str) -> bool {
    let n = name.strip_suffix('\n').unwrap_or(name);
    n == "send_message" || n.ends_with("__send_message")
}

/// kernel._edit_diff
fn edit_diff(inp: &Value) -> Result<String, String> {
    let edits = get(inp, "edits");
    let one = std::slice::from_ref(inp);
    let edits = if truthy(edits) { dicts(edits)? } else if at(inp, "old_string").is_some() { one } else { &[] };
    let mut lines = Vec::new();
    for e in edits {
        for (k, sign) in [("old_string", "- "), ("new_string", "+ ")] {
            let t = at(e, k).map_or(Ok(String::new()), py_str)?;
            lines.extend(splitlines(&t).into_iter().map(|ln| format!("{sign}{ln}")));
        }
    }
    Ok(lines.join("\n"))
}

/// The row's `askAnswer`: the questions as asked, nothing chosen.
fn ask_answer(inp: &Value) -> Result<Value, String> {
    let option = |o: &Value| Ok(obj(vec![("label", Value::Str(str_or(get(o, "label"))?)), ("description", Value::Str(str_or(get(o, "description"))?))]));
    let question = |q: &Value| {
        let header = get(q, "header");
        Ok(obj(vec![("question", Value::Str(str_or(get(q, "question"))?)),
                    ("header", if truthy(header) { Value::Str(py_str(header)?) } else { Value::Null }),
                    ("multiSelect", Value::Bool(truthy(get(q, "multiSelect")))),
                    ("options", Value::Array(dicts(get(q, "options"))?.iter().map(option).collect::<Result<_, String>>()?)),
                    ("chosen", Value::Array(vec![]))]))
    };
    Ok(Value::Array(dicts(get(inp, "questions"))?.iter().map(question).collect::<Result<_, String>>()?))
}

/// The row build_session appends for a tool_use block (`{"kind": "tool", …}`, its diff and its `askAnswer` with it), before any result.
/// `uuid` is the record's, `ts` its time as written (None: null).
pub fn tool_row(block: &Value, uuid: &Value, ts: Option<&str>) -> Result<Value, String> {
    let (none, input) = (Value::Object(vec![]), get(dict(block)?, "input"));
    let inp = if truthy(input) { dict(input)? } else { &none };
    let id = get(block, "id");
    if matches!(id, Value::Array(_) | Value::Object(_)) {
        return Err("an id that is no key".into()); // by_tool[id]
    }
    let name = text_or(get(block, "name"))?;
    let mut json = dumps(inp); // ASCII: a byte is a code point
    if !send_tool(name) {
        json.truncate(4000);
    }
    let mut row = obj(vec![("kind", s("tool")),
                           ("name", at(block, "name").cloned().unwrap_or_else(|| s("tool"))),
                           ("desc", Value::Str(str_or(get(inp, "description"))?.chars().take(200).collect())),
                           ("input", Value::Str(json)),
                           ("output", s("")),
                           ("isError", Value::Bool(false)),
                           ("uuid", uuid.clone()),
                           ("ts", ts.map_or(Value::Null, s)),
                           ("toolUseId", id.clone()),
                           ("file", if truthy(get(inp, "file_path")) { get(inp, "file_path").clone() } else { or_empty(get(inp, "path")) }),
                           ("diff", Value::Str(if matches!(name, "Edit" | "MultiEdit" | "Write") { edit_diff(inp)? } else { String::new() }))]);
    if name == "AskUserQuestion" {
        put(&mut row, "askAnswer", ask_answer(inp)?);
    }
    Ok(row)
}

/// `int(v)`: None where Python raises, Err for a number this side does not hold.
fn py_int(v: &Value) -> Result<Option<i64>, String> {
    let big = || Err("a line number past i64".into());
    let t = match v {
        Value::Int(i) => return Ok(Some(*i)),
        Value::Bool(b) => return Ok(Some(i64::from(*b))),
        Value::Float(f) if !f.is_finite() => return Ok(None),
        Value::Float(f) if f.abs() < 9e18 => return Ok(Some(*f as i64)),
        Value::Float(_) | Value::BigInt(_) => return big(),
        Value::Str(t) => t,
        _ => return Ok(None),
    };
    // of ASCII only C's isspace is stripped here, not U+001C to U+001F
    let t = t.trim_matches(|c: char| if c.is_ascii() { matches!(c, ' ' | '\t'..='\r') } else { is_space(c) });
    let (minus, digits) = match t.strip_prefix(['-', '+']) {
        Some(rest) => (t.starts_with('-'), rest),
        None => (false, t),
    };
    if digits.chars().any(|c| !c.is_ascii() && c.is_numeric()) {
        return Err("a line number in digits not ported".into());
    }
    if !digits.split('_').all(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit())) {
        return Ok(None);
    }
    let digits = digits.replace('_', "");
    if digits.len() > 4300 {
        return Ok(None); // sys.get_int_max_str_digits()
    }
    match format!("{}{digits}", if minus { "-" } else { "" }).parse() {
        Ok(n) => Ok(Some(n)),
        Err(_) => big(),
    }
}

/// kernel._patch_rows
pub fn patch_rows(patch: &Value) -> Result<Vec<Value>, String> {
    let mut rows = Vec::new();
    let row = |sign: &str, text: &str, old: Option<i64>, new: Option<i64>| {
        let no = |n: Option<i64>| n.map_or(Value::Null, Value::Int);
        obj(vec![("sign", s(sign)), ("text", s(text)), ("oldNo", no(old)), ("newNo", no(new))])
    };
    let next = |n: i64| n.checked_add(1).ok_or("a line number past i64");
    for h in list(patch) {
        let lines = get(h, "lines");
        if truthy(lines) && !matches!(lines, Value::Array(a) if a.iter().all(|x| text(x).is_some())) {
            continue;
        }
        let (Some(o), Some(n)) = (at(h, "oldStart"), at(h, "newStart")) else { continue };
        // one Python cannot read passes over the hunk, whatever the other is
        let (mut o, mut n) = match (py_int(o), py_int(n)) {
            (Ok(None), _) | (_, Ok(None)) => continue,
            (Ok(Some(o)), Ok(Some(n))) => (o, n),
            (Err(why), _) | (_, Err(why)) => return Err(why),
        };
        rows.push(row("@", &format!("@@ -{o} +{n} @@"), None, None));
        for ln in list(lines).iter().filter_map(text) {
            if let Some(rest) = ln.strip_prefix('+') {
                rows.push(row("+", rest, None, Some(n)));
                n = next(n)?;
            } else if let Some(rest) = ln.strip_prefix('-') {
                rows.push(row("-", rest, Some(o), None));
                o = next(o)?;
            } else {
                rows.push(row(" ", ln.strip_prefix(' ').unwrap_or(ln), Some(o), Some(n)));
                (o, n) = (next(o)?, next(n)?);
            }
            if rows.len() > 600 {
                return Ok(rows);
            }
        }
    }
    Ok(rows)
}

fn blocks(rows: &mut Value) -> Result<&mut Vec<Value>, String> {
    match rows {
        Value::Array(a) if a.iter().all(|b| matches!(b, Value::Object(_))) => Ok(a),
        _ => Err("questions that are no list of dicts".into()),
    }
}

/// kernel._ask_fill_answers, on the row's `askAnswer`: how many it filled.
pub fn ask_fill_answers(rows: &mut Value, answers: &Value) -> Result<i64, String> {
    let Value::Object(answers) = answers else { return Err("answers that are no dict".into()) };
    let amap: HashMap<&str, &Value> = answers.iter().map(|(k, v)| (strip(k), v)).collect(); // the last of a key wins
    let find = |k: &str| amap.get(strip(k)).copied().unwrap_or(&Value::Null);
    let mut filled = 0;
    for blk in blocks(rows)? {
        let mut ans = find(text_or(get(blk, "question"))?);
        if *ans == Value::Null && truthy(get(blk, "header")) {
            ans = find(&py_str(get(blk, "header"))?);
        }
        let chosen = match ans {
            Value::Null => continue,
            Value::Str(t) if t.is_empty() => continue,
            Value::Array(a) if a.is_empty() => continue,
            Value::Array(a) => a.iter().map(|v| py_str(v).map(Value::Str)).collect::<Result<_, _>>()?,
            v => vec![Value::Str(py_str(v)?)],
        };
        put(blk, "chosen", Value::Array(chosen));
        filled += 1;
    }
    Ok(filled)
}

/// The pairs `"<question>"="<answer>"` of kernel._ask_fill_chosen's pattern, `[“"]([^”"]*)[”"]\s*=\s*[“"]([^”"]*)[”"]`, in order.
fn quoted_pairs(t: &str) -> Vec<(&str, &str)> {
    const OPEN: [char; 2] = ['“', '"'];
    const CLOSE: [char; 2] = ['”', '"'];
    let quoted = |t: &str| -> Option<(usize, usize, usize)> {
        let c = t.chars().next().filter(|c| OPEN.contains(c))?.len_utf8();
        let end = c + t[c..].find(CLOSE)?;
        Some((c, end, end + t[end..].chars().next().map_or(0, char::len_utf8)))
    };
    let mut out = Vec::new();
    let mut i = 0;
    while let Some(from) = t[i..].find(OPEN).map(|n| i + n) {
        let Some((a, b, after)) = quoted(&t[from..]) else { break }; // nothing closes from here on
        let rest = t[from + after..].trim_start_matches(is_space).strip_prefix('=').map(|r| r.trim_start_matches(is_space));
        match rest.and_then(|r| quoted(r).map(|q| (r, q))) {
            Some((r, (c, d, end))) => {
                out.push((&t[from + a..from + b], &r[c..d]));
                i = t.len() - r.len() + end;
            }
            None => i = from + b, // an opener before that close would meet the same one
        }
    }
    out
}

/// kernel._ask_fill_chosen, on the row's `askAnswer`.
pub fn ask_fill_chosen(rows: &mut Value, output: &str) -> Result<(), String> {
    let mut pairs: Vec<(&str, &str)> = Vec::new();
    let mut place: HashMap<&str, usize> = HashMap::new();
    for (q, a) in quoted_pairs(output) {
        let q = strip(q);
        let i = *place.entry(q).or_insert(pairs.len());
        if i == pairs.len() { pairs.push((q, a)) } else { pairs[i].1 = a }
    }
    let find = |k: &str| place.get(strip(k)).map_or("", |i| pairs[*i].1);
    let blks = blocks(rows)?;
    let lone = if blks.len() == 1 { pairs.first().map(|p| p.1) } else { None };
    for blk in blks {
        let ans = match lone {
            Some(a) => a,
            None => match find(text_or(get(blk, "question"))?) {
                "" => find(text_or(get(blk, "header"))?),
                a => a,
            },
        };
        if ans.is_empty() {
            continue;
        }
        let labels = dicts(get(blk, "options"))?.iter().map(|o| str_or(get(o, "label"))).collect::<Result<Vec<_>, _>>()?;
        let label = |t: &str| labels.iter().any(|l| l == t);
        let mut chosen = vec![s(ans)];
        if truthy(get(blk, "multiSelect")) && !label(ans) {
            let parts: Vec<&str> = ans.split(',').map(strip).filter(|p| !p.is_empty()).collect();
            if parts.iter().any(|p| label(p)) {
                chosen = parts.into_iter().map(s).collect();
            }
        }
        put(blk, "chosen", Value::Array(chosen));
    }
    Ok(())
}

/// kernel._thought_tokens without its memory of the messages already counted: 0 for none.
pub fn thinking_tokens(message: &Value) -> Result<i64, String> {
    if text(get(message, "id")).is_none_or(str::is_empty) {
        return Ok(0);
    }
    match get(get(get(message, "usage"), "output_tokens_details"), "thinking_tokens") {
        Value::Int(n) => Ok((*n).max(0)),
        Value::BigInt(n) if !n.starts_with('-') => Err("a count of tokens past i64".into()),
        _ => Ok(0),
    }
}

/// kernel._interrupt_settle: `model` is the atom's message's.
pub fn interrupt_settle(rows: &[Value], text: &str, model: Option<&str>) -> bool {
    strip(text) == "No response requested."
        && (model == Some("<synthetic>")
            || rows.iter().rev().find(|r| !is(r, "thinking")).is_some_and(|r| truthy(get(r, "interruptMarker"))))
}

/// `row.get("kind") == kind`
fn is(row: &Value, kind: &str) -> bool {
    text(get(row, "kind")) == Some(kind)
}

/// kernel._stamp_interrupt_causes: rows may be dropped.
pub fn stamp_interrupt_causes(rows: &mut Vec<Value>, cuts: &[Value]) -> Result<(), String> {
    for r in rows.iter() {
        dict(r)?;
    }
    let has = |r: &Value, k: &str| truthy(get(r, k));
    for (c, run) in spend_cut_runs(rows, cuts)? {
        let (Some(&first), Some(&last)) = (run.first(), run.last()) else { continue };
        let ends = |r: &Value| is(r, "user") && (has(r, "human") || has(r, "romp") || has(r, "interruptMarker"));
        let end = rows[last + 1..].iter().position(ends).map_or(rows.len(), |n| last + 1 + n);
        for k in run {
            put(&mut rows[k], "interruptCause", s("spend"));
            let spend = obj(vec![("rate", or_empty(get(c, "rate"))), ("ceiling", or_empty(get(c, "ceiling")))]);
            put(&mut rows[k], "interruptSpend", spend);
        }
        drop_cut_settles(rows, first, end)?;
    }
    for i in 0..rows.len() {
        if !has(&rows[i], "interruptMarker") || text(get(&rows[i], "interruptCause")) == Some("spend") {
            continue;
        }
        for j in i + 1..rows.len() {
            let nxt = &rows[j];
            if !is(nxt, "user") {
                continue;
            }
            if has(nxt, "rompSystem") {
                let body = text_or(get(nxt, "md"))?;
                let cause = if body.contains(INTR_RESTART_SIG) { "restart" } else if body.contains(INTR_CRASH_SIG) { "crash" } else { break };
                put(&mut rows[i], "interruptCause", s(cause));
                drop_cut_settles(rows, i, j)?;
                break; // romp's own notice decides, matched or not
            }
            if has(nxt, "interruptMarker") || has(nxt, "human") {
                break;
            }
        }
    }
    rows.retain(|r| !has(r, "_dropSettle"));
    Ok(())
}

/// kernel._spend_cut_runs over kernel._stamp_interrupt_causes's reading of the rows: the cuts that made a stop, each with the
/// places of that stop's records.
fn spend_cut_runs<'a>(rows: &[Value], cuts: &'a [Value]) -> Result<Vec<(&'a Value, Vec<usize>)>, String> {
    #[derive(PartialEq)]
    enum Kind {
        Marker,
        Prompt,
        Skip,
        Other,
    }
    if cuts.is_empty() {
        return Ok(vec![]); // no time is asked for
    }
    let mut read = Vec::with_capacity(rows.len());
    for r in rows {
        let kind = match is(r, "user") {
            true if truthy(get(r, "interruptMarker")) => Kind::Marker,
            true if truthy(get(r, "human")) || truthy(get(r, "romp")) => Kind::Prompt,
            false if is(r, "thinking") => Kind::Skip,
            _ => Kind::Other,
        };
        // kernel._ev_epoch, for the kinds whose time is read
        let t = match text(get(r, "ts")) {
            Some(ts) if matches!(kind, Kind::Marker | Kind::Prompt) => parse_z(ts).map_err(|e| e.0.to_string())?,
            _ => None,
        };
        read.push((t, kind));
    }
    let mut out = Vec::new();
    for c in cuts {
        let floor = int(get(dict(c)?, "t"))?;
        if floor <= 0 {
            continue;
        }
        let mut hit = None;
        for (i, (t, kind)) in read.iter().enumerate() {
            let Some(t) = t.filter(|t| *t >= floor) else { continue };
            if *kind == Kind::Marker {
                hit = Some(i);
                break;
            }
            if t > floor {
                break; // a prompt landed first
            }
        }
        let Some(hit) = hit else { continue };
        let mut run = vec![hit];
        for (k, (_, kind)) in read.iter().enumerate().skip(hit + 1) {
            match kind {
                Kind::Skip => {}
                Kind::Marker => run.push(k),
                _ => break,
            }
        }
        out.push((c, run));
    }
    Ok(out)
}

/// kernel._drop_cut_settles
fn drop_cut_settles(rows: &mut [Value], i: usize, end: usize) -> Result<(), String> {
    let mut ids = BTreeSet::new(); // in code point order, as sorted() has them
    let id = |v: &Value| text(v).map(str::to_string).ok_or("a settle's uuid that is no text");
    for r in rows[i + 1..end].iter_mut().filter(|r| is(r, "assistant") && truthy(get(r, "interruptSettle"))) {
        if truthy(get(r, "uuid")) {
            ids.insert(id(get(r, "uuid"))?);
        }
        put(r, "_dropSettle", Value::Bool(true));
    }
    if ids.is_empty() {
        return Ok(());
    }
    match get(&rows[i], "settleUuids") {
        Value::Array(a) => ids.extend(a.iter().map(id).collect::<Result<Vec<_>, _>>()?),
        v if !truthy(v) => {}
        _ => return Err("settle uuids that are no list".into()),
    }
    put(&mut rows[i], "settleUuids", Value::Array(ids.into_iter().map(Value::Str).collect()));
    Ok(())
}

/// kernel._stamp_running_tools. A row's `ts` is a text or null (Python raises on another in an open turn; here it reads as none).
pub fn stamp_running_tools(rows: &mut [Value], stop: &str, open: bool) {
    for r in rows {
        if !is(r, "tool") || ["resultUuid", "isError", "agentRunning"].iter().any(|k| truthy(get(r, k))) {
            continue;
        }
        let running = open && text(get(r, "ts")).unwrap_or("") > stop;
        put(r, "running", Value::Bool(running));
    }
}

/// kernel._uniq_event_uuids, with nothing before the rows.
pub fn uniq_event_uuids(rows: &mut [Value]) -> Result<(), String> {
    let mut seen: HashMap<String, i64> = HashMap::new();
    for r in rows {
        let had = get(dict(r)?, "uuid");
        let u = if truthy(had) {
            text(had).ok_or("a uuid that is no text")?.to_string()
        } else {
            let u = match get(r, "kind") {
                Value::Str(k) if OVERLAY_KINDS.contains(&k.as_str()) => k.clone(),
                Value::Array(_) | Value::Object(_) => return Err("a kind that is no key".into()),
                _ => format!("ev:{}", &sha1::hex(dumps(&sorted(r)).as_bytes())[..12]),
            };
            put(r, "uuid", s(&u));
            u
        };
        let n = seen.entry(u.clone()).or_insert(0);
        *n += 1;
        if *n > 1 {
            let key = format!("{u}#{n}");
            put(r, "key", s(&key));
        }
    }
    Ok(())
}
