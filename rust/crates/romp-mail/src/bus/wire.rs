//! The bus's side of a connection, one request and one answer, as Python's http.server and the email parser it reads heads with take and
//! give them: HTTP/1.0, its own pages for what is no request, a head read to its end before anything is judged.
use super::clock::{Clock, Limit};
use super::hands::Hand;
use crate::halves::carried;
use crate::json::{Value, clip, dumps, loads_bytes, object, string};
use crate::py::{fill, is_space, repr};
use crate::sys::has_unacknowledged;
use crate::texts;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpStream};
use std::time::{Duration, Instant};

/// What the bus takes in one body; the kernel takes as much.
const BODY_MAX: usize = 1024 * 1024;
const LINE_MAX: usize = 65536;
/// How long a client may leave its answer where it is, which is how long the clients themselves wait: while the answer goes out, after each
/// piece it takes (a write that times out with a part gone is begun again, so one that takes no more is given up within twice this), and
/// after one with mail in it until it closes, before that counts as read. Python waits for ever, or not at all; but work ends with its
/// answer, and a bus that is to go waits for its work.
pub const CLIENT_WAIT: Duration = crate::client::WAIT;

pub struct Request {
    pub method: String,
    pub path: String,
    query: String,
    headers: Vec<(String, String)>,
}

pub struct Reply {
    pub status: u16,
    pub body: Value,
    /// Say that the connection ends, as after a body that was not read.
    pub closes: bool,
    /// The mail claimed for this answer: the list `messages` of the body.
    pub claimed: Option<Hand<'static>>,
}

impl Reply {
    pub fn new(status: u16, body: Value) -> Reply {
        Reply { status, body, closes: false, claimed: None }
    }

    pub fn error(status: u16, text: &str) -> Reply {
        Reply::new(status, object([("error", string(text))]))
    }
}

pub struct Wire<'a> {
    stream: BufReader<TcpStream>,
    clock: &'a Clock,
    /// HTTP/0.9, which a request line of two words is too: the answer is the body and nothing else.
    is_old: bool,
}

/// The connection ends in order whatever became of it: its peer reads an end, not a reset.
impl Drop for Wire<'_> {
    fn drop(&mut self) {
        let _ = self.stream.get_ref().shutdown(Shutdown::Write);
    }
}

fn latin(bytes: &[u8]) -> String {
    bytes.iter().map(|b| *b as char).collect()
}

impl Wire<'_> {
    pub fn new(stream: TcpStream, clock: &Clock) -> Wire<'_> {
        let _ = stream.set_write_timeout(Some(CLIENT_WAIT));
        Wire { stream: BufReader::new(stream), clock, is_old: true }
    }

    /// Whether the client still holds its end open, by a look at the socket that takes nothing from it. One that has closed only its
    /// sending half looks the same as one that is gone, and counts as gone: no client of the bus does that.
    pub fn is_there(&self) -> bool {
        let stream = self.stream.get_ref();
        if stream.set_nonblocking(true).is_err() {
            return true;
        }
        let looked = stream.peek(&mut [0]);
        let _ = stream.set_nonblocking(false);
        match looked {
            Ok(n) => n > 0,
            Err(e) => matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted),
        }
    }

    /// After an answer: whether the client read it to its end, waiting so long for its own. It closes in order then; with bytes left
    /// unread its system sends a reset, on macOS and Linux alike. One that closed before all of the answer was there has it still to
    /// acknowledge, and its reset follows its end. In doubt the answer was read, for mail is never handed out twice.
    pub fn was_read(&self, wait: Duration) -> bool {
        let mut stream = self.stream.get_ref();
        let _ = stream.shutdown(Shutdown::Write);
        let (until, mut rest) = (Instant::now() + wait, [0; 512]);
        while let Some(left) = until.checked_duration_since(Instant::now()).filter(|left| !left.is_zero()) {
            // this fails only on a connection that is gone, and there a read does not wait
            let _ = stream.set_read_timeout(Some(left));
            match stream.read(&mut rest) {
                Ok(0) => return !has_unacknowledged(stream) && matches!(stream.take_error(), Ok(None)),
                Ok(_) => {} // more than the one request; left unread here it would become a reset there
                Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                Err(e) => return matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut),
            }
        }
        true
    }

    fn line(&mut self) -> io::Result<Vec<u8>> {
        let mut line = Vec::new();
        self.stream.by_ref().take(LINE_MAX as u64 + 1).read_until(b'\n', &mut line)?;
        Ok(line)
    }

    /// The head of the request; None when there is none to answer, or when it has its answer.
    pub fn read(&mut self) -> io::Result<Option<Request>> {
        let raw = self.line()?;
        if raw.len() > LINE_MAX {
            self.is_old = false;
            return self.page(414, "Request-URI Too Long", "URI is too long", true);
        }
        let line = latin(&raw);
        let line = line.trim_end_matches(['\r', '\n']);
        let words: Vec<&str> = line.split(is_space).filter(|w| !w.is_empty()).collect();
        const BAD: &str = "Bad request syntax or unsupported method";
        match words[..] {
            [] => return Ok(None),
            [_, _, .., version] => {
                let number = |s: &str| (!s.is_empty() && s.len() <= 10 && s.bytes().all(|b| b.is_ascii_digit())).then(|| s.parse::<u64>().ok()).flatten();
                let numbers = version.strip_prefix("HTTP/").and_then(|v| v.split_once('.')).and_then(|(a, b)| number(a).zip(number(b)));
                match numbers {
                    None => return self.page(400, &format!("Bad request version ({})", repr(version)), BAD, true),
                    Some((2.., _)) => return self.page(505, &format!("Invalid HTTP version ({})", &version[5..]), "Cannot fulfill request", true),
                    Some(_) => self.is_old = version == "HTTP/0.9",
                }
                if words.len() > 3 {
                    return self.page(400, &format!("Bad request syntax ({})", repr(line)), BAD, true);
                }
            }
            [_] => return self.page(400, &format!("Bad request syntax ({})", repr(line)), BAD, true),
            [method, _] if method != "GET" => return self.page(400, &format!("Bad HTTP/0.9 request type ({})", repr(method)), BAD, true),
            _ => {}
        }
        let mut head = Vec::new();
        for lines in 1.. {
            let raw = self.line()?;
            if raw.len() > LINE_MAX {
                return self.page(431, "Line too long", "got more than 65536 bytes when reading header line", true);
            }
            if lines > 100 {
                return self.page(431, "Too many headers", "got more than 100 headers", true);
            }
            if matches!(raw[..], [] | [b'\n'] | [b'\r', b'\n']) {
                break;
            }
            head.extend(raw);
        }
        let method = words[0].to_string();
        if !matches!(method.as_str(), "GET" | "POST") {
            return self.page(501, &format!("Unsupported method ({})", repr(&method)), "Server does not support this operation", method != "HEAD");
        }
        let target = if words[1].starts_with("//") { format!("/{}", words[1].trim_start_matches('/')) } else { words[1].into() };
        let (path, query) = split_target(&target);
        Ok(Some(Request { method, path, query, headers: headers(&latin(&head)) }))
    }

    /// One of http.server's own pages.
    fn page(&mut self, status: u16, message: &str, why: &str, with_body: bool) -> io::Result<Option<Request>> {
        let safe = |s: &str| s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;");
        let body = format!(
            "<!DOCTYPE HTML>\n<html lang=\"en\">\n    <head>\n        <meta charset=\"utf-8\">\n        <title>Error response</title>\n    </head>\n    <body>\n        \
             <h1>Error response</h1>\n        <p>Error code: {status}</p>\n        <p>Message: {}.</p>\n        <p>Error code explanation: {status} - {}.</p>\n    \
             </body>\n</html>\n", safe(message), safe(why));
        let head = format!("Connection: close\r\nContent-Type: text/html;charset=utf-8\r\nContent-Length: {}\r\n", body.len());
        let mut out = self.head(status, message, &head);
        out.extend(if with_body { body.as_bytes() } else { b"" });
        self.stream.get_mut().write_all(&out)?;
        Ok(None)
    }

    fn head(&self, status: u16, reason: &str, head: &str) -> Vec<u8> {
        if self.is_old {
            return Vec::new();
        }
        let date = http_date(self.clock.seconds());
        let head = format!("HTTP/1.0 {status} {reason}\r\nServer: romp-mail\r\nDate: {date}\r\n{head}\r\n");
        head.chars().map(|c| c as u8).collect() // latin-1, as every character of it came
    }

    /// Ok: all of the answer went out, and may still be on its way.
    pub fn answer(&mut self, r: &Reply) -> io::Result<()> {
        let reason = match r.status {
            200 => "OK",
            400 => "Bad Request",
            403 => "Forbidden",
            404 => "Not Found",
            408 => "Request Timeout",
            409 => "Conflict",
            411 => "Length Required",
            413 => "Request Entity Too Large",
            503 => "Service Unavailable",
            _ => "",
        };
        let body = dumps(&r.body);
        let end = if r.closes { "Connection: close\r\n" } else { "" };
        let mut head = self.head(r.status, reason, &format!("Content-Type: application/json\r\nContent-Length: {}\r\n{end}", body.len()));
        head.extend(body.as_bytes());
        self.stream.get_mut().write_all(&head)
    }

    /// The request's body, the JSON object every post takes (Handler._body). Checked before a byte of it is read.
    pub fn body(&mut self, request: &Request) -> Result<Value, Reply> {
        let refused = |status, text: String| Reply { closes: true, ..Reply::error(status, &text) };
        if request.header("transfer-encoding").is_some_and(|v| !v.is_empty()) {
            return Err(refused(411, texts::BODY_CHUNKED.into()));
        }
        let mut lengths = request.headers.iter().filter(|(n, _)| n == "content-length").map(|(_, v)| crate::py::strip(v));
        let length = lengths.next().unwrap_or("0");
        if lengths.next().is_some() {
            return Err(refused(400, texts::BODY_TWO_LENGTHS.into()));
        }
        if !(1..=20).contains(&length.len()) || !length.bytes().all(|b| b.is_ascii_digit()) {
            return Err(refused(400, fill(texts::BODY_BAD_LENGTH, &[&clip(&string(length))])));
        }
        let n: u128 = length.parse().unwrap_or(u128::MAX);
        if n > BODY_MAX as u128 {
            return Err(refused(413, fill(texts::BODY_TOO_LARGE, &[&n.to_string(), &BODY_MAX.to_string()])));
        }
        let wait = self.clock.limit(Limit::Body);
        let _ = self.stream.get_ref().set_read_timeout(Some(wait));
        let mut raw = Vec::with_capacity(n as usize);
        let read = self.stream.by_ref().take(n as u64).read_to_end(&mut raw);
        let _ = self.stream.get_ref().set_read_timeout(None);
        match read {
            Err(e) if matches!(e.kind(), io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock) => {
                return Err(refused(408, fill(texts::BODY_LATE, &[&n.to_string(), &wait.as_secs_f64().to_string()])));
            }
            Err(_) => return Err(Reply::error(400, texts::BAD_JSON)),
            Ok(got) if (got as u128) < n => return Err(refused(400, fill(texts::BODY_SHORT, &[&got.to_string(), &n.to_string()]))),
            Ok(0) => return Ok(Value::Object(Vec::new())),
            Ok(_) => {}
        }
        match loads_bytes(&raw) {
            None => Err(Reply::error(400, texts::BAD_JSON)),
            Some(v @ Value::Object(_)) => Ok(v),
            Some(v) => Err(refused(400, fill(texts::BODY_NOT_OBJECT, &[&clip(&v)]))),
        }
    }
}

impl Request {
    #[cfg(test)]
    pub fn bare(method: &str, path: &str) -> Request {
        Request { method: method.into(), path: path.into(), query: String::new(), headers: Vec::new() }
    }

    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.iter().find(|(n, _)| n == name).map(|(_, v)| v.as_str())
    }

    /// `(parse_qs(query).get(name) or [none])[0]`.
    pub fn query(&self, name: &str) -> Option<String> {
        self.query.split('&').filter_map(|f| f.split_once('=')).find(|(n, v)| !v.is_empty() && unquote(n) == name).map(|(_, v)| carried(&unquote(v)))
    }
}

/// `unquote(s.replace("+", " "))`: a run of ASCII is undone as bytes, any other character stands as it is.
fn unquote(s: &str) -> String {
    let (mut out, mut run) = (String::new(), Vec::new());
    let mut rest = s;
    while let Some(c) = rest.chars().next() {
        let code = rest.as_bytes().get(1..3).filter(|h| c == '%' && h.iter().all(u8::is_ascii_hexdigit)).and_then(|_| u8::from_str_radix(&rest[1..3], 16).ok());
        rest = &rest[if code.is_some() { 3 } else { c.len_utf8() }..];
        if let Some(byte) = code {
            run.push(byte);
        } else if c.is_ascii() {
            run.push(if c == '+' { b' ' } else { c as u8 });
        } else {
            out.push_str(&String::from_utf8_lossy(&std::mem::take(&mut run)));
            out.push(c);
        }
    }
    out + &String::from_utf8_lossy(&run)
}

/// `urlparse(target)`'s path and query.
fn split_target(target: &str) -> (String, String) {
    let mut url = target.trim_start_matches(|c| c <= ' ');
    let mut scheme = "";
    if let Some((name, rest)) = url.split_once(':')
        && name.starts_with(|c: char| c.is_ascii_alphabetic())
        && name.chars().all(|c| c.is_ascii_alphanumeric() || "+-.".contains(c))
    {
        (scheme, url) = (name, rest);
    }
    if let Some(rest) = url.strip_prefix("//") {
        url = &rest[rest.find(['/', '?', '#']).unwrap_or(rest.len())..];
    }
    let url = url.split('#').next().unwrap_or("");
    let (mut path, query) = url.split_once('?').unwrap_or((url, ""));
    // one of the last part's parameters; urllib has a list of the schemes that have them
    if ["", "http", "https"].contains(&scheme.to_ascii_lowercase().as_str()) {
        let last = path.rfind('/').unwrap_or(0);
        path = &path[..path[last..].find(';').map_or(path.len(), |i| last + i)];
    }
    (path.into(), query.into())
}

/// The headers of a head as the email parser finds them, the names in lower case: a line that is none ends them, a value keeps the spaces
/// after it and the line ends inside it.
fn headers(head: &str) -> Vec<(String, String)> {
    let mut lines = Vec::new();
    let mut rest = head;
    while !rest.is_empty() {
        let end = rest.find(['\r', '\n']).map_or(rest.len(), |i| i + if rest[i..].starts_with("\r\n") { 2 } else { 1 });
        lines.push(&rest[..end]);
        rest = &rest[end..];
    }
    let mut out: Vec<(String, String)> = Vec::new();
    let mut is_open = false; // whether a line that goes on has a header to go on from
    for line in lines {
        let name = line.find(|c: char| !matches!(c, '!'..='9' | ';'..='~')).filter(|i| line[*i..].starts_with(':'));
        if line.starts_with([' ', '\t']) {
            if let Some((_, v)) = out.last_mut().filter(|_| is_open) {
                v.push_str(line);
            }
        } else if line.starts_with("From ") {
            is_open = false;
        } else if let Some(i) = name {
            is_open = i > 0;
            if is_open {
                out.push((line[..i].to_ascii_lowercase(), line[i + 1..].into()));
            }
        } else {
            break;
        }
    }
    for (_, v) in &mut out {
        *v = v.trim_start_matches([' ', '\t', '\r', '\n']).trim_end_matches(['\r', '\n']).into();
    }
    out
}

/// The calendar day of a number of days since 1970, and back.
pub fn civil(days: i64) -> (i64, u32, u32) {
    let z = days + 719468;
    let era = z.div_euclid(146097);
    let doe = z.rem_euclid(146097);
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    (yoe + era * 400 + (month <= 2) as i64, month as u32, (doy - (153 * mp + 2) / 5 + 1) as u32)
}

pub fn days(year: i64, month: u32, day: u32) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let (era, yoe) = (y.div_euclid(400), y.rem_euclid(400));
    let doy = (153 * ((month as i64 + 9) % 12) + 2) / 5 + day as i64 - 1;
    era * 146097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719468
}

fn http_date(t: i64) -> String {
    let (day, second) = (t.div_euclid(86400), t.rem_euclid(86400));
    let (y, m, d) = civil(day);
    let weekday = ["Thu", "Fri", "Sat", "Sun", "Mon", "Tue", "Wed"][day.rem_euclid(7) as usize];
    let month = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][m as usize - 1];
    format!("{weekday}, {d:02} {month} {y:04} {:02}:{:02}:{:02} GMT", second / 3600, second / 60 % 60, second % 60)
}

#[cfg(test)]
mod tests {
    use super::*;

    // What CPython 3.12 answers.
    #[test]
    fn a_target_splits_as_urllib_splits_it() {
        for (given, path, query) in [("/ping;x", "/ping", ""), ("/a;b/c;d?x=1;2#f", "/a;b/c", "x=1;2"), ("http://h:1/ping?a", "/ping", "a"), ("x:y", "y", ""), ("1:2", "1:2", ""),
                                     ("?a=b", "", "a=b"), ("http:/ping", "/ping", ""), ("/a#b?c=d", "/a", "")] {
            assert_eq!(split_target(given), (path.into(), query.into()), "{given}");
        }
        let r = Request { method: "GET".into(), path: "/a".into(), query: "token=&token=a%20b+c&id=%zz%41\u{e9}%c3%a9&n=%ff".into(), headers: vec![] };
        assert_eq!((r.query("token"), r.query("id"), r.query("n"), r.query("x")), (Some("a b c".into()), Some("%zzA\u{e9}\u{e9}".into()), Some("\u{fffd}".into()), None));
    }

    #[test]
    fn a_head_reads_as_the_email_parser_reads_it() {
        let pairs = |s| headers(s).into_iter().map(|(n, v)| format!("{n}={v}")).collect::<Vec<_>>().join("|");
        assert_eq!(pairs("x-romp-TOKEN:   tok  \r\ncontent-length:12\r\nA: b\r\n c\r\nnocolon\r\nB: 1\r\n"), "x-romp-token=tok  |content-length=12|a=b\r\n c");
        assert_eq!(pairs(": x\r\nA\x0bB: 1\rC: 2\r\n"), "");
        assert_eq!(pairs(" lead\r\nG: 1\rH:\r\n"), "g=1|h=");
        assert_eq!(pairs("X: \u{e9} \u{ff}\r\nFrom x\r\n y\r\nG: 1\r\n"), "x=\u{e9} \u{ff}|g=1");
    }

    const MOMENT: Duration = Duration::from_secs(1);

    /// Whether an answer with a body of `size` counts as read by a client that does `then` with its end of the connection, whose bytes
    /// it is told the number of; and how long that took.
    fn is_read(size: usize, then: impl FnOnce(TcpStream, usize) + Send) -> (bool, Duration) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let stream = listener.accept().unwrap().0;
        let st = crate::state::State { root: "/".into(), port: 1, kernel_port: 1, token: String::new() };
        let clock = Clock::open(&st).unwrap();
        let reply = Reply::new(200, string(&"x".repeat(size)));
        std::thread::scope(|s| {
            let mut wire = Wire::new(stream, &clock);
            wire.is_old = false;
            wire.stream.get_ref().set_write_timeout(Some(Duration::from_millis(500))).unwrap();
            let whole = wire.head(200, "OK", &format!("Content-Type: application/json\r\nContent-Length: {}\r\n", size + 2)).len() + size + 2;
            let client = s.spawn(move || then(client, whole));
            let is_out = wire.answer(&reply).is_ok();
            let start = Instant::now();
            let is_read = is_out && wire.was_read(MOMENT);
            let took = start.elapsed();
            client.join().unwrap();
            (is_read, took)
        })
    }

    #[test]
    fn an_answer_was_read_when_its_client_read_all_of_it() {
        let read = |mut c: &TcpStream, n: usize| c.read_exact(&mut vec![0; n]).unwrap();
        for (size, times) in [(10, 300), (5_000, 300), (3_000_000, 10)] {
            for i in 0..times {
                let (all, took) = is_read(size, |mut c, whole| if i % 2 == 0 { read(&c, whole) } else { assert_eq!(c.read_to_end(&mut Vec::new()).unwrap(), whole) });
                assert!(all && took < MOMENT, "{size} {took:?}");
                // about the moment of the answer, before it or after
                assert!(!is_read(size, |_, _| ()).0, "{size}, and gone at once");
            }
            for left in [1, size / 2, size + 2] {
                assert!(!is_read(size, |c, whole| read(&c, whole - left)).0, "{size}, and {left} left");
            }
        }
        assert!(!is_read(20_000_000, |_, _| std::thread::sleep(Duration::from_secs(1))).0, "one that leaves it where it is for longer than the bus writes");
        // in doubt it was read: by one that says more, and one that keeps the connection
        assert!(is_read(10, |mut c, whole| {
            c.write_all(b"more").unwrap();
            read(&c, whole);
        }).0);
        let (all, took) = is_read(10, |c, whole| {
            read(&c, whole);
            std::thread::sleep(2 * MOMENT);
        });
        assert!(all && took >= MOMENT && took < 2 * MOMENT, "{took:?}");
        assert!(!is_read(3000, |c, _| {
            read(&c, 100);
            std::thread::sleep(MOMENT / 2);
        }).0, "one that goes in the middle, after a while");
    }

    #[test]
    fn days_and_dates() {
        assert_eq!(http_date(1772964000), "Sun, 08 Mar 2026 10:00:00 GMT");
        assert_eq!((civil(0), civil(-1), civil(11016)), ((1970, 1, 1), (1969, 12, 31), (2000, 2, 29)));
        for d in (-800000..800000).step_by(997) {
            let (y, m, day) = civil(d);
            assert_eq!(days(y, m, day), d);
        }
    }
}
