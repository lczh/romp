//! Small requests on the loopback, asked as urllib asks them and failing in its words. What the bus answers with is bus/wire.rs.
use crate::json::{Value, loads};
use crate::py;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::time::Duration;

/// Why there is no answer, by how far the request got.
#[derive(Debug, Clone, PartialEq)]
pub enum Fault {
    /// It did not go out whole (urllib's URLError; its reason).
    Unsent(String),
    /// It went out, and waiting for the answer failed (an OSError): it may have been acted on.
    Unanswered(String),
    /// What came back is not an answer, or not all of one.
    Broken(String),
}

impl Fault {
    pub fn text(&self) -> &str {
        let (Fault::Unsent(s) | Fault::Unanswered(s) | Fault::Broken(s)) = self;
        s
    }
}

#[derive(Debug)]
pub struct Answer {
    pub status: u16,
    pub reason: String,
    /// What came of the body, and why that is not all of it.
    pub body: Vec<u8>,
    pub cut: Option<Fault>,
}

impl Answer {
    pub fn is_ok(&self) -> bool {
        self.status / 100 == 2
    }

    /// The body as JSON, an empty one as `{}`.
    pub fn json(&self) -> Result<Value, Fault> {
        if let Some(f) = &self.cut {
            return Err(f.clone());
        }
        let text = py::decode(&self.body).map_err(|f| Fault::Broken(f.text))?;
        loads(if text.is_empty() { "{}" } else { text }).map_err(|f| Fault::Broken(f.text))
    }
}

/// The words of a wait that ran out on this side, which have no number, or of the system's own error, ETIMEDOUT among them.
fn worded(e: &io::Error) -> String {
    let ours = e.kind() == io::ErrorKind::WouldBlock || e.kind() == io::ErrorKind::TimedOut && e.raw_os_error().is_none();
    if ours { "timed out".into() } else { py::errno(e) }
}

/// One request to `port` on the loopback, with `token` if it is not empty; `wait` bounds each step of it, as a socket's timeout does.
pub fn ask(port: u16, method: &str, target: &str, token: &str, body: Option<&str>, wait: Duration) -> Result<Answer, Fault> {
    let unsent = |e: io::Error| Fault::Unsent(worded(&e));
    let mut stream = TcpStream::connect_timeout(&SocketAddr::from((Ipv4Addr::LOCALHOST, port)), wait).map_err(unsent)?;
    // macOS refuses these on a connection that is gone already; there nothing waits, and the write says what is wrong
    let _ = stream.set_read_timeout(Some(wait)).and_then(|()| stream.set_write_timeout(Some(wait)));
    let kind = body.map(|b| format!("Content-Type: application/json\r\nContent-Length: {}\r\n", b.len())).unwrap_or_default();
    let token = if token.is_empty() { String::new() } else { format!("X-Romp-Token: {token}\r\n") };
    let head = format!("{method} {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept-Encoding: identity\r\nUser-Agent: romp-mail\r\n\
                        {token}{kind}Connection: close\r\n\r\n");
    stream.write_all((head + body.unwrap_or("")).as_bytes()).map_err(unsent)?;
    answer(&mut BufReader::new(stream))
}

fn answer(from: &mut impl BufRead) -> Result<Answer, Fault> {
    let unanswered = |e: io::Error| Fault::Unanswered(worded(&e));
    let (status, reason) = loop {
        let line = head_line(from).map_err(unanswered)?;
        if line.is_empty() {
            return Err(Fault::Unanswered("Remote end closed connection without response".into()));
        }
        let mut words = line.trim_end().splitn(3, ' ');
        let status = words.next().filter(|v| v.starts_with("HTTP/")).and(words.next()).and_then(|s| s.parse::<u16>().ok()).filter(|s| (100..1000).contains(s));
        let Some(status) = status else { return Err(Fault::Broken(line)) };
        if status != 100 {
            break (status, words.next().unwrap_or("").trim().to_string());
        }
        while !head_line(from).map_err(unanswered)?.trim_end().is_empty() {}
    };
    let (mut length, mut chunked) = (None, false);
    loop {
        let line = head_line(from).map_err(unanswered)?;
        let Some((name, value)) = line.trim_end().split_once(':') else { break };
        match name.to_ascii_lowercase().as_str() {
            "content-length" => length = value.trim().parse::<usize>().ok(),
            "transfer-encoding" => chunked = value.trim().eq_ignore_ascii_case("chunked"),
            _ => {}
        }
    }
    let mut body = Vec::new();
    let cut = if chunked { read_chunks(from, &mut body) } else { read_length(from, length, &mut body) };
    Ok(Answer { status, reason, body, cut })
}

/// A line of the head, latin-1 as HTTP has it; "" at the end of the stream.
fn head_line(from: &mut impl BufRead) -> io::Result<String> {
    let mut line = Vec::new();
    from.take(65537).read_until(b'\n', &mut line)?;
    Ok(line.iter().map(|b| *b as char).collect())
}

fn read_length(from: &mut impl BufRead, length: Option<usize>, body: &mut Vec<u8>) -> Option<Fault> {
    let had = body.len();
    let read = match length {
        Some(n) => from.take(n as u64).read_to_end(body),
        None => from.read_to_end(body),
    };
    let got = body.len() - had;
    match read {
        Err(e) => Some(Fault::Unanswered(worded(&e))),
        Ok(_) if length.is_some_and(|n| got < n) => Some(Fault::Broken(format!("IncompleteRead({got} bytes read, {} more expected)", length.unwrap_or(0) - got))),
        Ok(_) => None,
    }
}

fn read_chunks(from: &mut impl BufRead, body: &mut Vec<u8>) -> Option<Fault> {
    loop {
        let size = match head_line(from) {
            Ok(line) => usize::from_str_radix(line.split(';').next().unwrap_or("").trim(), 16),
            Err(e) => return Some(Fault::Unanswered(worded(&e))),
        };
        let Ok(size) = size else { return Some(Fault::Broken(format!("IncompleteRead({} bytes read)", body.len()))) };
        if size == 0 {
            return None;
        }
        if let Some(f) = read_length(from, Some(size), body) {
            return Some(f);
        }
        if let Err(e) = head_line(from) {
            return Some(Fault::Unanswered(worded(&e)));
        }
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use crate::json::dumps;
    use std::net::TcpListener;

    const WAIT: Duration = Duration::from_millis(300);

    /// The port of a server that answers one request with these bytes.
    pub fn said(bytes: &'static [u8]) -> u16 {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        std::thread::spawn(move || {
            let (mut s, _) = l.accept().unwrap();
            let _ = s.read(&mut [0; 4096]);
            let _ = s.write_all(bytes);
        });
        port
    }

    #[test]
    fn a_client_hears_an_answer_or_says_how_far_it_got() {
        let get = |port| ask(port, "GET", "/x", "t", None, WAIT);
        let ok = get(said(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\n{\"a\r\n5;x\r\n\": 1}\r\n0\r\n\r\n")).unwrap();
        assert_eq!((ok.status, dumps(&ok.json().unwrap())), (200, "{\"a\": 1}".into()));
        assert_eq!(get(said(b"HTTP/1.0 503 Service Unavailable\r\n\r\n{}")).unwrap().reason, "Service Unavailable");
        let cut = get(said(b"HTTP/1.0 200 OK\r\nContent-Length: 9\r\n\r\n{\"a\"")).unwrap();
        assert_eq!(cut.json().unwrap_err(), Fault::Broken("IncompleteRead(4 bytes read, 5 more expected)".into()));
        assert_eq!(get(said(b"")).unwrap_err(), Fault::Unanswered("Remote end closed connection without response".into()));
        assert_eq!(get(said(b"what\r\n")).unwrap_err(), Fault::Broken("what\r\n".into()));
        let closed = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        assert!(matches!(get(closed).unwrap_err(), Fault::Unsent(s) if s.ends_with("Connection refused")));
        let silent = TcpListener::bind("127.0.0.1:0").unwrap();
        assert_eq!(get(silent.local_addr().unwrap().port()).unwrap_err(), Fault::Unanswered("timed out".into()));
    }
}
