//! The chat's rows from the transcript (kernel.build_session's loop over a range of turns). What asks the disk or a backend about a
//! finished row (path links, previews, pins, task outputs, queue ids) stays the kernel's.
pub mod book;
pub mod finish;
pub mod rows;
pub mod text;
pub mod tools;

use crate::{list, obj, s, text as word};
use romp_json::Value;

/// `romp-read --fn`, for the tests: a helper by its name, over the arguments of Python's.
pub fn call(name: &str, args: &[Value]) -> Result<Value, String> {
    let at = |i: usize| args.get(i).unwrap_or(&Value::Null);
    let str_at = |i: usize| word(at(i)).ok_or_else(|| format!("argument {i} is no text"));
    let pair = |(a, b): (String, String)| Value::Array(vec![Value::Str(a), Value::Str(b)]);
    let opt = |v: Option<String>| v.map_or(Value::Null, Value::Str);
    Ok(match name {
        "split_reminders" => {
            let (p, r) = text::split_reminders(str_at(0)?);
            Value::Array(vec![Value::Str(p), Value::Array(r.into_iter().map(Value::Str).collect())])
        }
        "strip_harness_preamble" => pair(text::strip_harness_preamble(str_at(0)?)),
        "parse_teammate_message" => Value::Array(text::parse_teammate_message(str_at(0)?)),
        "split_followup" => {
            let (goal, body, is, ctx) = text::split_followup(str_at(0)?);
            Value::Array(vec![opt(goal), Value::Str(body), Value::Bool(is), opt(ctx)])
        }
        "strip_fork_opener" => Value::Str(text::strip_fork_opener(str_at(0)?)),
        "injected_source" => {
            let reminders: Vec<String> = list(at(2)).iter().filter_map(|r| word(r).map(str::to_string)).collect();
            text::injected_source(at(0), at(1), &reminders, word(at(3)).unwrap_or(""))?
        }
        "romp_system_gist" => opt(text::romp_system_gist(str_at(0)?)?),
        "spend_ceiling" => Value::Bool(text::spend_ceiling(str_at(0)?)),
        "echo_text_key" => Value::Str(text::echo_text_key(str_at(0)?)),
        "msg_tag" => opt(text::msg_tag(str_at(0)?)),
        "strip_hook_notices" => Value::Str(text::strip_hook_notices(str_at(0)?)),
        "user_images" => Value::Array(text::user_images(list(at(0)), str_at(1)?, *at(2) == Value::Bool(true))?),
        "iso" => Value::Str(tools::iso(crate::num(at(0)).ok_or("no number")?)),
        "tool_row" => tools::tool_row(at(0), at(1), word(at(2)))?,
        "patch_rows" => Value::Array(tools::patch_rows(at(0))?),
        "ask_fill_answers" => {
            let mut rows = at(0).clone();
            let n = tools::ask_fill_answers(&mut rows, at(1))?;
            Value::Array(vec![rows, Value::Int(n)])
        }
        "ask_fill_chosen" => {
            let mut rows = at(0).clone();
            tools::ask_fill_chosen(&mut rows, str_at(1)?)?;
            rows
        }
        "thinking_tokens" => Value::Int(tools::thinking_tokens(at(0))?),
        "interrupt_settle" => Value::Bool(tools::interrupt_settle(list(at(0)), str_at(1)?, word(at(2)))),
        "stamp_interrupt_causes" => {
            let mut rows = list(at(0)).to_vec();
            tools::stamp_interrupt_causes(&mut rows, list(at(1)))?;
            Value::Array(rows)
        }
        "stamp_running_tools" => {
            let mut rows = list(at(0)).to_vec();
            tools::stamp_running_tools(&mut rows, str_at(1)?, *at(2) == Value::Bool(true));
            Value::Array(rows)
        }
        "mail_ids" => Value::Array(finish::mail_ids(str_at(0)?).into_iter().map(s).collect()),
        "postal_intent" => Value::Str(finish::intent(at(0), str_at(1)?)?),
        "cli_send" => finish::cli_send(str_at(0)?).map_or(Value::Null, |(k, p, b)| Value::Array(vec![k.map_or(Value::Null, s), s(p), s(b)])),
        "shell_unquote" => opt(finish::unquote(str_at(0)?)),
        "reads_mail" => Value::Bool(finish::reads_mail(at(0))?),
        "uniq_event_uuids" => {
            let mut rows = list(at(0)).to_vec();
            tools::uniq_event_uuids(&mut rows)?;
            Value::Array(rows)
        }
        "wire" => wire(at(0), at(1), at(2))?,
        _ => return Err(format!("no helper {name}")),
    })
}

/// romp_views::wire for the tests: `[a browser's number, {"slot", "page" (null: the last again), "delta", "led", "resync", "floor"}, now]`
/// to what goes to it: null, `["whole", text]` or `["delta", text]`, and whether a floor still stands.
fn wire(who: &Value, of: &Value, now: &Value) -> Result<Value, String> {
    use romp_views::wire::{BARS, Build, FEED, Out, Pane};
    use std::cell::RefCell;
    use std::collections::HashMap;
    thread_local! {
        static PANES: RefCell<HashMap<String, Pane>> = RefCell::default();
        static BUILD: RefCell<Option<Build>> = const { RefCell::new(None) };
    }
    let on = |k: &str| *crate::get(of, k) == Value::Bool(true);
    let page = crate::get(of, "page");
    BUILD.with_borrow_mut(|b| {
        if *page != Value::Null {
            *b = Some(Build::new(if word(crate::get(of, "slot")) == Some("bars") { &BARS } else { &FEED }, page.clone())?);
        }
        let b = b.as_ref().ok_or("no page yet")?;
        PANES.with_borrow_mut(|all| {
            let p = all.entry(romp_json::dumps(who)).or_default();
            (p.delta, p.led, p.resync) = (on("delta"), on("led"), on("resync") || p.resync);
            if let Value::Int(f) = crate::get(of, "floor") {
                p.floor = Some(*f);
            }
            let went = match p.push(b, crate::num(now).ok_or("no clock")?.as_f64())? {
                Out::Nothing => Value::Null,
                Out::Whole => Value::Array(vec![s("whole"), s(b.text())]),
                Out::Delta(t) => Value::Array(vec![s("delta"), Value::Str(t)]),
            };
            Ok(Value::Array(vec![went, Value::Bool(p.floor.is_some())]))
        })
    })
}

/// One line in, one line out: `{"fn", "args"}` to `{"ok": value}` or `{"refused": why}`.
pub fn serve() {
    use std::io::BufRead;
    for line in std::io::stdin().lock().lines().map_while(Result::ok) {
        let got = romp_transcript::decode(line.as_bytes()).map_err(|e| e.reason().to_string());
        let got = got.and_then(|m| call(word(crate::get(&m, "fn")).unwrap_or(""), list(crate::get(&m, "args"))));
        let row = match got {
            Ok(v) => obj(vec![("ok", v)]),
            Err(why) => obj(vec![("refused", s(&why))]),
        };
        println!("{}", romp_json::dumps(&row));
    }
}
