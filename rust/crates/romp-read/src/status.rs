//! The status of an open chat (kernel.build_session's `status`, every key in its order) and the cards under its rows: what the session is at, as its
//! row on the timeline has it (row.rs), its timer, what stopped it, and what its live row says. What only a backend or the kernel knows
//! comes with the question, and is no proof of anything here.
use crate::awaiting::plain;
use crate::helpers::World;
use crate::row::{self, Paint};
use crate::{get, int, num, obj, s, text, truthy};
use romp_json::Value;
use romp_views::layer3::TURN_OPEN_STATES;
use romp_views::record::Num;

type Res<T> = Result<T, String>;

fn had<'a>(v: &'a Value, k: &str) -> Option<&'a Value> {
    if let Value::Object(o) = v { o.iter().find(|(n, _)| n == k).map(|(_, v)| v) } else { None }
}

/// `v or other`
fn or(v: &Value, other: Value) -> Value {
    if truthy(v) { v.clone() } else { other }
}

/// `int(v) or None`
fn some(v: &Value) -> Res<Value> {
    int(v).map(|n| if n == 0 { Value::Null } else { Value::Int(n) })
}

/// kernel._turn_end: a states log's last state, when it came, and whether the backend gave the turn up after it.
fn turn_end(log: &[Value]) -> (&str, f64, bool) {
    log.iter().fold(("", 0.0, false), |at, r| match text(get(r, "state")) {
        Some(st) => (st, had(r, "t").map_or(at.1, |t| num(t).map_or(0.0, |t| t.as_f64())), false),
        None => (at.0, at.1, at.2 || truthy(get(r, "turnCut"))),
    })
}

/// kernel._turn_open: by the event that ends a turn, in the session's log or its anchor's. Not the chip's open turn, which a prompt taken and a sleep
/// move, and which counts a lost message placed among the turns.
fn turn_open(w: &World, naps: &[(Num, Num)], anchor: &[Value]) -> bool {
    let turns = &w.shown.turns;
    let real = &turns[..turns.iter().rposition(|t| !t.echo).map_or(0, |i| i + 1)];
    let state = text(get(w.live, "state")).unwrap_or("");
    let (own, other) = (turn_end(w.states), turn_end(anchor));
    let (st, _, cut) = if !other.0.is_empty() && (own.0.is_empty() || other.1 > own.1) { other } else { own };
    if st.is_empty() {
        return row::working(real, naps, state);
    }
    !cut && TURN_OPEN_STATES.contains(&st) && (row::working(real, naps, "") || TURN_OPEN_STATES.contains(&state))
}

/// `{"status", "cards": those of the kinds compacting, clearing, reconnecting, retrying and apiError, "note": the record whose note among the rows gives
/// way to the last of them}`. `ask`: what row::at reads, and `cmap`; `exists`, whether there is a transcript; `backend`, where the live row names none;
/// `launch`, why the backend could not start it; `gate`, the tries of the automatic retry and the time of the next; `needs`, its cards that
/// need the person; `label`, the machine's login; and `given`, the values that stand in the status as they came. `anchor`: the log it was begun under.
pub fn status(w: &World, ask: &Value, naps: &[(Num, Num)], anchor: &[Value]) -> Res<Value> {
    let (at, tm) = (row::at(w, ask, naps)?, |k: &str| get(w.live, k));
    let over = !at.open && !at.waits();
    let err = if over { w.api_error()? } else { Value::Null };
    // the card asks the backend why it did not start, the chip the live row (row::at): neither reads the other's word
    let launch = Some(get(ask, "launch")).filter(|l| over && !truthy(&err) && !truthy(get(l, "limit"))).unwrap_or(&Value::Null);
    let backend = or(tm("backend"), get(ask, "backend").clone());
    let mut cards = Vec::new();
    if row::compacting(w, ask, naps, &w.tree.turns) {
        cards.push(obj(vec![("kind", s("compacting"))]));
    }
    if truthy(get(ask, "clearing")) {
        cards.push(obj(vec![("kind", s("clearing"))]));
    }
    if truthy(tm("effortPending")) {
        cards.push(obj(vec![("kind", s("reconnecting")), ("effort", or(tm("effort"), s(""))), ("waits", or(tm("relaunchWaits"), s("")))]));
    }
    if text(tm("state")) == Some("retrying") {
        cards.push(obj(vec![("kind", s("retrying")), ("retries", Value::Int(int(tm("retryCount"))?)), ("info", or(tm("retryInfo"), Value::Null))]));
    }
    if truthy(&err) {
        cards.push(obj(vec![("kind", s("apiError")), ("text", get(&err, "text").clone()), ("status", get(&err, "status").clone())]));
    } else if truthy(launch) {
        let said = get(launch, "text");
        let whole = truthy(get(launch, "dep")) || text(&backend) == Some("codex");
        cards.push(obj(vec![("kind", s("apiError")), ("text", if whole { said.clone() } else { s(&format!("This session's claude process could not start — {}", plain(said))) })]));
    }
    // the turn's start while it is open, else the time of the last message that has one
    let last = w.shown.turns.iter().rev().flat_map(|t| t.atoms.iter().rev()).map(|a| a.t()).find(|t| t.truthy());
    let since = match if at.open { w.shown.turns.last().map(|t| t.t) } else { last }.filter(|t| t.truthy()) {
        None => Value::Null,
        Some(Num::Int(t)) => Value::Int(t * 1000),
        Some(Num::Float(t)) => Value::Int((t * 1000.0) as i64),
    };
    let done = |status: Value, cards: Vec<Value>| obj(vec![("status", status), ("cards", Value::Array(cards)), ("note", get(&err, "uuid").clone())]);
    if !truthy(w.live) {
        return Ok(done(obj(vec![("state", s("closed")), ("sinceEpoch", since), ("faded", Value::Bool(true))]), cards));
    }
    let chip = if matches!(at.state, "working" | "ready") && truthy(tm("spawning")) && !truthy(get(ask, "exists")) { "opening" } else { at.state };
    let ids = |awaited: bool| w.split(awaited, |t| get(t, "tid").clone()).map(|v| Value::Array(crate::list(&v).iter().filter(|i| truthy(i)).cloned().collect()));
    let given = |k: &str| had(get(ask, "given"), k).cloned().ok_or_else(|| format!("no value for the status's {k}"));
    let (needs, gate, paint) = (given("needsYou")?, crate::list(get(ask, "gate")), Paint::of(w.live, get(ask, "cmap"))?);
    let [tries, next] = gate else { return Err("no retry gate".into()) };
    // the live row's words as Python takes them: as a bool, `or ""`, or as they stand, a null too, and "" only where the row has no such key
    let flag = |k: &str| Value::Bool(truthy(tm(k)));
    let word = |k: &str| or(tm(k), s(""));
    let kept = |k: &str| had(w.live, k).cloned().unwrap_or_else(|| s(""));
    let fails = |k: &str| Value::Bool(truthy(get(&err, k)));
    let said = |k: &str| at.said(k).or_else(|| paint.color(k)).expect("one of theirs");
    let status = obj(vec![
        ("state", s(chip)),
        ("sinceEpoch", since),
        ("faded", Value::Bool(row::faded(w, chip)?)),
        ("turnOpen", Value::Bool(turn_open(w, naps, anchor))),
        ("awaitingWhy", or(get(&at.wait, "why"), Value::Null)),
        ("awaitingKind", said("awaitingKind")),
        ("awaitingPeers", said("awaitingPeers")),
        ("awaitingCount", said("awaitingCount")),
        ("awaitingItems", said("awaitingItems")),
        ("awaitingTasks", if at.waits() { or(&w.awaited()?, or(get(&at.wait, "tasks"), Value::Array(vec![]))) } else { Value::Array(vec![]) }),
        ("awaitingTaskIds", if at.waits() { ids(true)? } else { Value::Array(vec![]) }),
        ("bgServiceIds", ids(false)?),
        ("apiTooLong", fails("tooLong")),
        ("apiSpendLimit", fails("spendLimit")),
        ("apiModelLimit", fails("modelLimit")),
        ("apiAuthErr", fails("authErr")),
        ("apiLaunch", Value::Bool(chip == "blocked" && !truthy(&err))),
        ("apiNoRetry", Value::Bool(truthy(get(if truthy(&err) { &err } else { launch }, "noRetry")))),
        ("apiRefusal", fails("refusal")),
        ("needsYou", needs.clone()),
        ("needsYouCount", if needs == Value::Null { Value::Null } else if truthy(&needs) { Value::Int(int(get(ask, "needs"))?.max(1)) } else { Value::Int(0) }),
        ("notices", given("notices")?),
        ("retrySuppressed", given("retrySuppressed")?),
        ("retryNextAt", some(next)?),
        ("retryTries", some(tries)?),
        ("spendStill", given("spendStill")?),
        ("backend", backend),
        ("model", tm("model").clone()),
        ("effort", tm("effort").clone()),
        ("mode", kept("mode")),
        ("modePending", flag("modePending")),
        ("fast", if truthy(tm("fastReason")) { s("") } else { kept("fast") }),
        ("fastPending", flag("fastPending")),
        ("fastCapable", given("fastCapable")?),
        ("subagentStandard", flag("subagentStandard")),
        ("subagentStandardOffered", flag("subagentStandardOffered")),
        ("subagentStandardRetry", flag("subagentStandardRetry")),
        ("subagentSpeed", kept("subagentSpeed")),
        ("modelFallback", tm("modelFallback").clone()),
        ("auth", kept("auth")),
        ("authOwn", flag("authOwn")),
        ("authLive", kept("authLive")),
        ("authBoth", given("authBoth")?),
        ("authAvail", given("authAvail")?),
        ("authPickUnavailable", kept("authPickUnavailable")),
        ("authAcct", given("authAcct")?),
        ("authLogin", kept("authLogin")),
        ("authLabel", or(tm("authLabel"), get(ask, "label").clone())),
        ("authLoginLive", tm("authLoginLive").clone()),
        ("authPending", flag("authPending")),
        ("relaunchWaits", word("relaunchWaits")),
        ("modelWait", word("modelWait")),
        ("relaunchCuts", word("relaunchCuts")),
        ("modelPending", given("modelPending")?),
        ("effortPending", flag("effortPending")),
        ("ctx", if *tm("context") == Value::Null { s("") } else { s(&plain(tm("context"))) }),
        ("ctxOver", flag("ctxOver")),
        ("modelColor", said("modelColor")),
        ("effortColor", said("effortColor")),
        ("modelTone", said("modelTone")),
        ("effortTone", said("effortTone")),
        ("ctxTone", said("ctxTone")),
        ("ctxColor", said("ctxColor")),
    ]);
    Ok(done(status, cards))
}
