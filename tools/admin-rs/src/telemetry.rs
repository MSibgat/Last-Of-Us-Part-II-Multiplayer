use std::collections::{BTreeMap, HashMap};
use std::ffi::CString;
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use flate2::read::GzDecoder;
use regex::Regex;
use rusqlite::{params, Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::timeutil;

const KEEP_DAYS: i64 = 30;
const MAX_BUCKETS: i64 = 360;
const TOP: usize = 8;
const MAX_KEYS: usize = 2000;
const RANGES: [(&str, i64); 6] = [("1h", 3600), ("6h", 21600), ("24h", 86400), ("3d", 259200), ("7d", 604800), ("30d", 2592000)];
const SUMS: [&str; 12] = [
    "log.lines", "db.locks", "db.held_ms", "db.waited_ms", "db.slow_waits", "db.waits_6s", "db.slow_holds", "perf.reports", "perf.stalls250",
    "perf.stalls1s", "perf.vram", "perf.penalized",
];
const SUBTAGS: [&str; 6] = ["START-MATCH", "PING-CHECK", "LOSS-CHECK", "ONEWAY", "STATUS", "PING-LOC"];
const CLASSES: [(&str, &str); 15] = [
    ("connection reset", "reset"),
    ("broken pipe", "broken pipe"),
    ("timed out", "timed out"),
    ("connection refused", "refused"),
    ("connection closed", "closed"),
    ("socket lost", "socket lost"),
    ("not loaded", "load timeout"),
    ("database is locked", "db locked"),
    ("database table is locked", "db locked"),
    ("no route", "no route"),
    ("unreachable", "unreachable"),
    ("unexpected eof", "eof"),
    ("panick", "panic"),
    ("timeout", "timeout"),
    ("refused", "refused"),
];

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Agg {
    Avg,
    Sum,
    Max,
}

pub fn agg_of(name: &str) -> Agg {
    if name.ends_with("_max") || name == "perf.worst" {
        Agg::Max
    } else if name.starts_with("err:") || name.starts_with("site.") || SUMS.contains(&name) {
        Agg::Sum
    } else {
        Agg::Avg
    }
}

fn range_secs(r: &str) -> Option<i64> {
    RANGES.iter().find(|(n, _)| *n == r).map(|(_, s)| *s)
}

#[derive(Default, Clone, Copy)]
struct Acc {
    sum: f64,
    n: u32,
    max: f64,
}

impl Acc {
    fn add(&mut self, v: f64) {
        if self.n == 0 || v > self.max {
            self.max = v;
        }
        self.sum += v;
        self.n += 1;
    }

    fn value(&self, a: Agg) -> f64 {
        match a {
            Agg::Avg => self.sum / self.n.max(1) as f64,
            Agg::Sum => self.sum,
            Agg::Max => self.max,
        }
    }
}

#[derive(Default)]
pub struct Minutes {
    m: BTreeMap<i64, HashMap<String, Acc>>,
}

pub type MinuteRows = Vec<(i64, Vec<(String, f64)>)>;

impl Minutes {
    pub fn add(&mut self, t: i64, k: &str, v: f64) {
        if !v.is_finite() {
            return;
        }
        let e = self.m.entry(t - t.rem_euclid(60)).or_default();
        match e.get_mut(k) {
            Some(a) => a.add(v),
            None => {
                let mut a = Acc::default();
                a.add(v);
                e.insert(k.to_string(), a);
            }
        }
    }

    pub fn take_before(&mut self, cut: i64) -> MinuteRows {
        let rest = self.m.split_off(&cut);
        let done = std::mem::replace(&mut self.m, rest);
        done.into_iter()
            .map(|(t, ks)| {
                let mut kv: Vec<(String, f64)> = ks.into_iter().map(|(k, a)| {
                    let v = a.value(agg_of(&k));
                    (k, v)
                }).collect();
                kv.sort_by(|a, b| a.0.cmp(&b.0));
                (t, kv)
            })
            .collect()
    }

    fn last(&self) -> Option<i64> {
        self.m.keys().next_back().copied()
    }
}

fn tok_after(toks: &[&str], key: &str) -> Option<f64> {
    toks.iter().position(|t| *t == key).and_then(|i| toks.get(i + 1)).and_then(|s| s.parse::<f64>().ok())
}

pub fn site_name(raw: &str) -> Option<String> {
    let norm = raw.replace('\\', "/");
    let mut s = norm.as_str();
    while let Some(r) = s.strip_prefix("src/").or_else(|| s.strip_prefix("d/")).or_else(|| s.strip_prefix("../")) {
        s = r;
    }
    let (file, line) = s.rsplit_once(':')?;
    let file_ok = !file.is_empty() && file.len() <= 48 && file.bytes().all(|b| b.is_ascii_alphanumeric() || b"_-./".contains(&b));
    let line_ok = !line.is_empty() && line.len() <= 6 && line.bytes().all(|b| b.is_ascii_digit());
    (file_ok && line_ok).then(|| format!("{}:{}", file, line))
}

fn tag_ok(t: &str) -> bool {
    !t.is_empty()
        && t.len() <= 24
        && t.bytes().next().map(|b| b.is_ascii_alphabetic()).unwrap_or(false)
        && t.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

pub fn err_key(body: &str) -> Option<String> {
    let first = body.split_whitespace().next()?;
    let maybe = body.contains("ERR") || body.contains("Error(") || body.contains("panick") || first == "SESSION" || first == "EVT";
    if !maybe {
        return None;
    }
    let toks: Vec<&str> = body.split_whitespace().collect();
    let lower = body.to_ascii_lowercase();
    let mut tag = first.trim_end_matches(':');
    let mut hit = false;
    for (i, t) in toks.iter().enumerate() {
        if *t == "ERR" {
            hit = true;
            if i > 0 && SUBTAGS.contains(&toks[i - 1]) {
                tag = toks[i - 1];
            }
            break;
        }
        if let Some(p) = t.strip_suffix("-ERR") {
            hit = true;
            if i == 0 || SUBTAGS.contains(&p) {
                tag = p;
            }
            break;
        }
    }
    if !hit {
        hit = body.contains("Error(")
            || lower.contains("panicked")
            || (first == "SESSION" && lower.contains("conn closed") && lower.rsplit_once("s:").map(|(_, r)| r.contains("error")).unwrap_or(false))
            || (first == "EVT" && (lower.contains("socket lost") || lower.contains("load-timeout")));
    }
    if !hit || first == "CHAT" || !tag_ok(tag) {
        return None;
    }
    let class = CLASSES.iter().find(|(p, _)| lower.contains(p)).map(|(_, c)| *c).unwrap_or("other");
    Some(format!("err:{} {}", tag, class))
}

fn perf_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"^stalls>=250ms (\d+) >=1s (\d+) worst (\d+) ms(?: avg frame ([0-9.]+) ms)?").expect("perf re"))
}

fn penalty_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"-> host penalty (\d+) ms").expect("penalty re"))
}

fn parse_dblock(body: &str, out: &mut dyn FnMut(&str, f64)) {
    let mut parts = body.split(" | ");
    let head: Vec<&str> = parts.next().unwrap_or("").split_whitespace().collect();
    if let Some(i) = head.iter().position(|t| *t == "locks") {
        if let Some(n) = i.checked_sub(1).and_then(|j| head[j].parse::<f64>().ok()) {
            out("db.locks", n);
        }
    }
    if let Some(v) = tok_after(&head, "held") {
        out("db.held_ms", v);
    }
    if let Some(v) = tok_after(&head, "waited") {
        out("db.waited_ms", v);
    }
    if let Some(p) = head.iter().find_map(|t| t.strip_prefix('(').and_then(|t| t.strip_suffix("%)")).and_then(|t| t.parse::<f64>().ok())) {
        out("db.held_pct", p);
    }
    for p in parts {
        let toks: Vec<&str> = p.split_whitespace().collect();
        let Some(site) = toks.first().and_then(|s| site_name(s)) else { continue };
        if let Some(v) = tok_after(&toks, "held") {
            out(&format!("site.held:{}", site), v);
        }
        if let Some(v) = tok_after(&toks, "waited") {
            out(&format!("site.wait:{}", site), v);
        }
        if let Some(n) = toks.iter().find_map(|t| t.strip_prefix("n=")).and_then(|t| t.parse::<f64>().ok()) {
            out(&format!("site.n:{}", site), n);
        }
    }
}

fn parse_perf(body: &str, out: &mut dyn FnMut(&str, f64)) {
    let Some(i) = body.rfind("stalls>=250ms ") else { return };
    let tail = &body[i..];
    let Some(c) = perf_re().captures(tail) else { return };
    let num = |k: usize| c.get(k).and_then(|m| m.as_str().parse::<f64>().ok());
    out("perf.reports", 1.0);
    if let Some(v) = num(1) {
        out("perf.stalls250", v);
    }
    if let Some(v) = num(2) {
        out("perf.stalls1s", v);
    }
    if let Some(v) = num(3) {
        out("perf.worst", v);
    }
    if let Some(v) = num(4).filter(|v| *v > 0.0) {
        out("perf.frame", v);
    }
    if tail.split_whitespace().any(|t| t == "vram-over") {
        out("perf.vram", 1.0);
    }
    if let Some(p) = penalty_re().captures(tail).and_then(|c| c.get(1)).and_then(|m| m.as_str().parse::<f64>().ok()) {
        if p > 0.0 {
            out("perf.penalized", 1.0);
        }
    }
}

pub fn parse_body(body: &str, out: &mut dyn FnMut(&str, f64)) {
    out("log.lines", 1.0);
    let tag = body.split(' ').next().unwrap_or("");
    match tag {
        "STATUS" => {
            for t in body.split_whitespace().skip(1) {
                let Some((k, v)) = t.split_once('=') else { continue };
                let name = match k {
                    "online" => "players",
                    "queue" => "queue",
                    "matches" => "matches",
                    "tcp" => "tcp",
                    "polls" => "polls",
                    _ => continue,
                };
                if let Ok(v) = v.parse::<f64>() {
                    out(name, v);
                    if name == "players" {
                        out("players_max", v);
                    }
                }
            }
        }
        "MEM" => {
            let toks: Vec<&str> = body.split_whitespace().collect();
            for (k, name) in [("heap", "mem.heap"), ("sqlite", "mem.sqlite"), ("rss", "mem.rss"), ("threads", "mem.threads")] {
                if let Some(v) = tok_after(&toks, k) {
                    out(name, v);
                }
            }
        }
        "DB-LOCK" => parse_dblock(body, out),
        "DB-WAIT" | "DB-HOLD" => {
            let Some(ms) = body.split_whitespace().nth(1).and_then(|s| s.parse::<f64>().ok()) else { return };
            if tag == "DB-WAIT" {
                out("db.slow_waits", 1.0);
                if ms >= 6000.0 {
                    out("db.waits_6s", 1.0);
                }
                out("db.wait_max", ms);
            } else {
                out("db.slow_holds", 1.0);
                out("db.hold_max", ms);
            }
        }
        "PERF" => parse_perf(body, out),
        "CHAT" => {}
        _ => {
            if let Some(k) = err_key(body) {
                out(&k, 1.0);
            }
        }
    }
}

pub fn hms(line: &[u8]) -> Option<(i32, i32, i32)> {
    if line.len() < 11 || line[0] != b'[' || line[3] != b':' || line[6] != b':' || line[9] != b']' || line[10] != b' ' {
        return None;
    }
    let d = |i: usize| -> Option<i32> {
        let (a, b) = (line[i], line[i + 1]);
        (a.is_ascii_digit() && b.is_ascii_digit()).then(|| ((a - b'0') * 10 + (b - b'0')) as i32)
    };
    let (h, m, s) = (d(1)?, d(4)?, d(7)?);
    (h < 24 && m < 60 && s < 62).then_some((h, m, s))
}

pub struct Clock {
    y: i32,
    mo: i32,
    d: i32,
    last: i64,
    end: Option<i64>,
}

impl Clock {
    pub fn from_header(line: &str) -> Option<Clock> {
        let s = line.trim_end().strip_prefix("# daemon")?;
        let toks: Vec<&str> = s.split_whitespace().collect();
        if toks.len() < 5 {
            return None;
        }
        let (y, mo, d, h, mi, se) = timeutil::parse_ctime(&toks[toks.len() - 5..].join(" "))?;
        Some(Clock { y, mo, d, last: timeutil::mktime(y, mo, d, h, mi, se) as i64, end: None })
    }

    pub fn from_end(end: f64) -> Clock {
        let l = timeutil::localtime(end);
        Clock { y: l.year, mo: l.month, d: l.day, last: end as i64, end: Some(end as i64) }
    }

    pub fn start(&self) -> i64 {
        self.last
    }

    fn shift(&mut self, days: i32) {
        let t = timeutil::mktime(self.y, self.mo, self.d + days, 12, 0, 0);
        let l = timeutil::localtime(t);
        self.y = l.year;
        self.mo = l.month;
        self.d = l.day;
    }

    pub fn at(&mut self, h: i32, mi: i32, s: i32) -> i64 {
        let mut t = timeutil::mktime(self.y, self.mo, self.d, h, mi, s) as i64;
        if let Some(e) = self.end.take() {
            if t > e + 120 {
                self.shift(-1);
                t = timeutil::mktime(self.y, self.mo, self.d, h, mi, s) as i64;
            }
        } else if t < self.last - 6 * 3600 {
            self.shift(1);
            t = timeutil::mktime(self.y, self.mo, self.d, h, mi, s) as i64;
        }
        self.last = t;
        t
    }
}

pub struct Feed<'a> {
    pub clock: Option<Clock>,
    pub end: f64,
    pub skip: i64,
    pub acc: &'a mut Minutes,
}

impl Feed<'_> {
    pub fn line(&mut self, raw: &[u8]) {
        let line = raw.strip_suffix(b"\n").unwrap_or(raw);
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        if line.starts_with(b"# daemon") {
            if let Some(c) = Clock::from_header(&String::from_utf8_lossy(line)) {
                self.clock = Some(c);
            }
            return;
        }
        let Some((h, mi, s)) = hms(line) else { return };
        let end = self.end;
        let t = self.clock.get_or_insert_with(|| Clock::from_end(end)).at(h, mi, s);
        if t < self.skip {
            return;
        }
        let body = String::from_utf8_lossy(&line[11..]);
        let acc = &mut *self.acc;
        parse_body(&body, &mut |k, v| acc.add(t, k, v));
    }

    pub fn read<R: BufRead>(&mut self, r: &mut R, partial: bool) -> u64 {
        let mut used = 0u64;
        let mut buf = Vec::with_capacity(512);
        loop {
            buf.clear();
            match r.read_until(b'\n', &mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if partial && buf.last() != Some(&b'\n') {
                        break;
                    }
                    used += n as u64;
                    self.line(&buf);
                }
            }
        }
        used
    }
}

pub fn proc_cpu(stat: &str) -> Option<(u64, u64, u64, u64, usize)> {
    let mut first = None;
    let mut n = 0usize;
    for l in stat.lines() {
        if l.starts_with("cpu ") {
            let v: Vec<u64> = l.split_whitespace().skip(1).filter_map(|x| x.parse().ok()).collect();
            if v.len() >= 8 {
                let total: u64 = v[..8].iter().sum();
                first = Some((total, v[3], v[4], v[7]));
            }
        } else if l.starts_with("cpu") && l.as_bytes().get(3).map(|b| b.is_ascii_digit()).unwrap_or(false) {
            n += 1;
        }
    }
    first.map(|(t, i, w, s)| (t, i, w, s, n.max(1)))
}

pub fn proc_mem(meminfo: &str) -> HashMap<String, f64> {
    let mut m = HashMap::new();
    for l in meminfo.lines() {
        let Some((k, rest)) = l.split_once(':') else { continue };
        if let Some(v) = rest.split_whitespace().next().and_then(|x| x.parse::<f64>().ok()) {
            m.insert(k.trim().to_string(), v);
        }
    }
    m
}

pub fn proc_net(dev: &str) -> (u64, u64) {
    let mut rx = 0u64;
    let mut tx = 0u64;
    for l in dev.lines().skip(2) {
        let Some((name, rest)) = l.split_once(':') else { continue };
        let name = name.trim();
        if name == "lo" || name.is_empty() {
            continue;
        }
        let v: Vec<u64> = rest.split_whitespace().filter_map(|x| x.parse().ok()).collect();
        if v.len() >= 9 {
            rx = rx.saturating_add(v[0]);
            tx = tx.saturating_add(v[8]);
        }
    }
    (rx, tx)
}

fn disk_used_pct(p: &Path) -> Option<f64> {
    let c = CString::new(p.as_os_str().as_bytes()).ok()?;
    let mut s: libc::statvfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statvfs(c.as_ptr(), &mut s) } != 0 {
        return None;
    }
    let used = (s.f_blocks as u64).saturating_sub(s.f_bfree as u64) as f64;
    let avail = s.f_bavail as f64;
    (used + avail > 0.0).then(|| used / (used + avail) * 100.0)
}

#[derive(Default)]
struct HostPrev {
    t: f64,
    cpu: Option<(u64, u64, u64, u64)>,
    net: Option<(u64, u64)>,
}

fn host_sample(prev: &mut HostPrev, disk_dir: &Path, now: f64, ncpu: &mut usize) -> Vec<(String, f64)> {
    let mut out: Vec<(String, f64)> = Vec::new();
    let read = |p: &str| std::fs::read_to_string(p).unwrap_or_default();
    let dt = now - prev.t;
    if let Some((total, idle, iow, steal, n)) = proc_cpu(&read("/proc/stat")) {
        *ncpu = n;
        if let Some((pt, pi, pw, ps)) = prev.cpu {
            let d = total.saturating_sub(pt) as f64;
            if d > 0.0 {
                let di = idle.saturating_sub(pi) as f64;
                let dw = iow.saturating_sub(pw) as f64;
                let ds = steal.saturating_sub(ps) as f64;
                out.push(("host.cpu".into(), ((d - di - dw) / d * 100.0).clamp(0.0, 100.0)));
                out.push(("host.iowait".into(), (dw / d * 100.0).clamp(0.0, 100.0)));
                out.push(("host.steal".into(), (ds / d * 100.0).clamp(0.0, 100.0)));
            }
        }
        prev.cpu = Some((total, idle, iow, steal));
    }
    if let Some(l1) = read("/proc/loadavg").split_whitespace().next().and_then(|x| x.parse::<f64>().ok()) {
        out.push(("host.load1".into(), l1));
    }
    let mem = proc_mem(&read("/proc/meminfo"));
    if let (Some(t), Some(a)) = (mem.get("MemTotal"), mem.get("MemAvailable")) {
        if *t > 0.0 {
            out.push(("host.mem_used_pct".into(), (1.0 - a / t) * 100.0));
            out.push(("host.mem_used_mb".into(), (t - a) / 1024.0));
        }
    }
    if let (Some(t), Some(f)) = (mem.get("SwapTotal"), mem.get("SwapFree")) {
        out.push(("host.swap_used_mb".into(), (t - f).max(0.0) / 1024.0));
    }
    let net = proc_net(&read("/proc/net/dev"));
    if let Some((rx, tx)) = prev.net {
        if dt > 1.0 && net.0 >= rx && net.1 >= tx {
            out.push(("host.net_rx".into(), (net.0 - rx) as f64 * 8.0 / dt / 1e6));
            out.push(("host.net_tx".into(), (net.1 - tx) as f64 * 8.0 / dt / 1e6));
        }
    }
    prev.net = Some(net);
    if let Some(p) = disk_used_pct(disk_dir) {
        out.push(("host.disk_used_pct".into(), p));
    }
    prev.t = now;
    out
}

pub struct LogFile {
    pub path: PathBuf,
    pub gz: bool,
    pub start: i64,
}

fn header_of(path: &Path, gz: bool) -> Option<i64> {
    let f = File::open(path).ok()?;
    let mut line = String::new();
    if gz {
        BufReader::new(GzDecoder::new(f).take(512)).read_line(&mut line).ok()?;
    } else {
        BufReader::new(f.take(512)).read_line(&mut line).ok()?;
    }
    Clock::from_header(&line).map(|c| c.start())
}

pub fn log_files(cur: &Path) -> Vec<LogFile> {
    let mut out: Vec<LogFile> = Vec::new();
    let Some(dir) = cur.parent() else { return out };
    let stem = cur.file_name().map(|n| n.to_string_lossy().split('.').next().unwrap_or("").to_string()).unwrap_or_default();
    let mut cand: Vec<(PathBuf, bool)> = vec![(cur.to_path_buf(), false)];
    for p in crate::logindex::rotated(cur) {
        cand.push((p, false));
    }
    if let Ok(rd) = std::fs::read_dir(dir.join("log-archive")) {
        for e in rd.flatten() {
            let name = e.file_name().to_string_lossy().into_owned();
            if !stem.is_empty() && name.starts_with(&format!("{}-", stem)) && name.ends_with(".gz") {
                cand.push((e.path(), true));
            }
        }
    }
    for (p, gz) in cand {
        if let Some(start) = header_of(&p, gz) {
            out.push(LogFile { path: p, gz, start });
        }
    }
    out.sort_by(|a, b| a.start.cmp(&b.start).then(a.gz.cmp(&b.gz)).then((a.path != cur).cmp(&(b.path != cur))));
    out.dedup_by_key(|f| f.start);
    out
}

struct Tail {
    path: PathBuf,
    ino: u64,
    off: u64,
    clock: Option<Clock>,
}

#[derive(Default, Clone)]
struct Status {
    ncpu: usize,
    phase: String,
    files_done: usize,
    files_total: usize,
    error: String,
    upto: i64,
}

#[derive(Clone)]
struct Droplet {
    id: u64,
    name: String,
    region: String,
    vcpus: u64,
    memory: u64,
    disk: u64,
    monitoring: bool,
}

#[derive(Default)]
struct DoCache {
    droplets: Option<(f64, Vec<Droplet>)>,
    metrics: HashMap<String, (f64, Value)>,
}

pub struct Telemetry {
    pub db: PathBuf,
    do_token: Option<PathBuf>,
    status: Mutex<Status>,
    do_cache: Mutex<DoCache>,
    do_fetch: Mutex<()>,
}

fn round3(v: f64) -> Value {
    if v.is_finite() {
        json!((v * 1000.0).round() / 1000.0)
    } else {
        Value::Null
    }
}

fn open_rw(p: &Path) -> rusqlite::Result<Connection> {
    let c = Connection::open(p)?;
    c.busy_timeout(Duration::from_secs(5))?;
    c.execute_batch(
        "PRAGMA journal_mode=WAL;
         PRAGMA synchronous=NORMAL;
         CREATE TABLE IF NOT EXISTS keys(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
         CREATE TABLE IF NOT EXISTS pts(ts INTEGER NOT NULL, kid INTEGER NOT NULL, v REAL NOT NULL, PRIMARY KEY(ts, kid)) WITHOUT ROWID;
         CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);",
    )?;
    Ok(c)
}

struct Store {
    c: Connection,
    keys: HashMap<String, i64>,
}

impl Store {
    fn open(p: &Path) -> rusqlite::Result<Store> {
        let c = open_rw(p)?;
        let mut keys = HashMap::new();
        {
            let mut st = c.prepare("SELECT name, id FROM keys")?;
            let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
            for r in rows.flatten() {
                keys.insert(r.0, r.1);
            }
        }
        Ok(Store { c, keys })
    }

    fn meta_i64(&self, k: &str) -> i64 {
        self.c
            .query_row("SELECT v FROM meta WHERE k = ?1", [k], |r| r.get::<_, String>(0))
            .optional()
            .ok()
            .flatten()
            .and_then(|s| s.parse().ok())
            .unwrap_or(0)
    }

    fn write(&mut self, rows: &MinuteRows, upto: Option<i64>) -> rusqlite::Result<()> {
        let tx = self.c.transaction()?;
        for (t, kv) in rows {
            for (k, v) in kv {
                let id = match self.keys.get(k) {
                    Some(id) => *id,
                    None => {
                        if self.keys.len() >= MAX_KEYS {
                            continue;
                        }
                        tx.execute("INSERT OR IGNORE INTO keys(name) VALUES (?1)", [k])?;
                        let id: i64 = tx.query_row("SELECT id FROM keys WHERE name = ?1", [k], |r| r.get(0))?;
                        self.keys.insert(k.clone(), id);
                        id
                    }
                };
                tx.prepare_cached("INSERT OR REPLACE INTO pts(ts, kid, v) VALUES (?1, ?2, ?3)")?.execute(params![t, id, v])?;
            }
        }
        if let Some(u) = upto {
            tx.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('upto', ?1)", [u.to_string()])?;
        }
        tx.commit()
    }

    fn prune(&self, before: i64) -> rusqlite::Result<usize> {
        self.c.execute("DELETE FROM pts WHERE ts < ?1", [before])
    }
}

struct Sampler {
    tel: Arc<Telemetry>,
    cur_log: Box<dyn Fn() -> String + Send>,
    disk_dir: PathBuf,
    store: Store,
    acc: Minutes,
    tail: Option<Tail>,
    host: HostPrev,
    upto: i64,
    pruned: f64,
}

impl Sampler {
    fn set_status(&self, f: impl FnOnce(&mut Status)) {
        f(&mut self.tel.status.lock().unwrap_or_else(|e| e.into_inner()));
    }

    fn flush(&mut self, cut: i64) {
        if cut <= self.upto {
            return;
        }
        let rows = self.acc.take_before(cut);
        match self.store.write(&rows, Some(cut)) {
            Ok(()) => {
                self.upto = cut;
                self.set_status(|s| {
                    s.upto = cut;
                    s.error.clear();
                });
            }
            Err(e) => self.set_status(|s| s.error = format!("telemetry store: {}", e)),
        }
    }

    fn catch_up(&mut self) {
        let cur = (self.cur_log)();
        if cur.is_empty() {
            self.set_status(|s| s.phase = "no daemon log".into());
            return;
        }
        let cur = PathBuf::from(cur);
        let now = timeutil::now();
        let floor = self.upto.max(now as i64 - KEEP_DAYS * 86400);
        let files = log_files(&cur);
        let todo: Vec<usize> = (0..files.len())
            .filter(|&i| files.get(i + 1).map(|n| n.start).unwrap_or(i64::MAX) >= floor)
            .collect();
        self.set_status(|s| {
            s.phase = "backfill".into();
            s.files_total = todo.len();
            s.files_done = 0;
        });
        for (n, &i) in todo.iter().enumerate() {
            let f = &files[i];
            if f.path == cur {
                break;
            }
            let Ok(fh) = File::open(&f.path) else { continue };
            let end = files.get(i + 1).map(|x| x.start as f64).unwrap_or(now);
            let mut feed = Feed { clock: None, end, skip: floor, acc: &mut self.acc };
            if f.gz {
                feed.read(&mut BufReader::with_capacity(1 << 16, GzDecoder::new(fh)), false);
            } else {
                feed.read(&mut BufReader::with_capacity(1 << 16, fh), false);
            }
            if let Some(last) = self.acc.last() {
                self.flush(last);
            }
            self.set_status(|s| s.files_done = n + 1);
            std::thread::sleep(Duration::from_millis(20));
        }
        self.tail = Some(Tail { path: cur, ino: 0, off: 0, clock: None });
        self.read_tail(floor);
        let now = timeutil::now() as i64 - 5;
        self.flush(now - now.rem_euclid(60));
        self.set_status(|s| s.phase = "live".into());
    }

    fn read_from(&mut self, path: &Path, off: u64, clock: Option<Clock>, skip: i64) -> Option<(u64, Option<Clock>)> {
        let mut fh = File::open(path).ok()?;
        fh.seek(SeekFrom::Start(off)).ok()?;
        let mut feed = Feed { clock, end: timeutil::now(), skip, acc: &mut self.acc };
        let used = feed.read(&mut BufReader::with_capacity(1 << 16, fh), true);
        Some((off + used, feed.clock))
    }

    fn read_tail(&mut self, skip: i64) {
        let cur = (self.cur_log)();
        if cur.is_empty() {
            return;
        }
        let cur = PathBuf::from(cur);
        let Ok(md) = std::fs::metadata(&cur) else { return };
        let mut t = self.tail.take().unwrap_or(Tail { path: cur.clone(), ino: 0, off: 0, clock: None });
        if t.ino != 0 && (t.ino != md.ino() || t.path != cur) {
            let old = crate::logindex::rotated(&t.path).into_iter().find(|p| std::fs::metadata(p).map(|m| m.ino() == t.ino).unwrap_or(false));
            if let Some(old) = old {
                let _ = self.read_from(&old, t.off, t.clock.take(), skip);
            }
            t = Tail { path: cur.clone(), ino: md.ino(), off: 0, clock: None };
        }
        if t.ino == 0 {
            t.ino = md.ino();
        }
        if md.len() < t.off {
            t.off = 0;
            t.clock = None;
        }
        if let Some((off, clock)) = self.read_from(&cur, t.off, t.clock.take(), skip) {
            t.off = off;
            t.clock = clock;
        }
        self.tail = Some(t);
    }

    fn tick(&mut self) {
        let now = self.sample_host();
        let skip = self.upto;
        self.read_tail(skip);
        let cut = (now as i64 - 5) - (now as i64 - 5).rem_euclid(60);
        self.flush(cut);
        if now - self.pruned > 3600.0 {
            self.pruned = now;
            let _ = self.store.prune(now as i64 - KEEP_DAYS * 86400);
        }
    }

    fn sample_host(&mut self) -> f64 {
        let now = timeutil::now();
        let mut ncpu = 0;
        let host = host_sample(&mut self.host, &self.disk_dir, now, &mut ncpu);
        if !host.is_empty() {
            let t = now as i64;
            let rows = vec![(t - t.rem_euclid(60), host)];
            if let Err(e) = self.store.write(&rows, None) {
                self.set_status(|s| s.error = format!("telemetry store: {}", e));
            }
        }
        self.set_status(|s| s.ncpu = ncpu);
        now
    }
}

pub fn start(tel: Arc<Telemetry>, cur_log: Box<dyn Fn() -> String + Send>, disk_dir: PathBuf) {
    let spawned = std::thread::Builder::new().name("telemetry".into()).spawn(move || {
        unsafe {
            libc::setpriority(libc::PRIO_PROCESS as _, 0, 10);
        }
        let store = loop {
            match Store::open(&tel.db) {
                Ok(s) => break s,
                Err(e) => {
                    tel.status.lock().unwrap_or_else(|e| e.into_inner()).error = format!("telemetry store: {}", e);
                    std::thread::sleep(Duration::from_secs(60));
                }
            }
        };
        let upto = store.meta_i64("upto");
        let mut s = Sampler { tel, cur_log, disk_dir, store, acc: Minutes::default(), tail: None, host: HostPrev::default(), upto, pruned: 0.0 };
        s.set_status(|st| st.upto = upto);
        s.sample_host();
        s.catch_up();
        loop {
            let now = timeutil::now();
            let wait = 60.0 - now.rem_euclid(60.0) + 7.0;
            std::thread::sleep(Duration::from_secs_f64(wait));
            s.tick();
        }
    });
    if let Err(e) = spawned {
        eprintln!("telemetry: cannot start: {}", e);
    }
}

struct Bucket {
    sum: f64,
    cnt: f64,
    max: f64,
}

impl Telemetry {
    pub fn new(db: PathBuf, do_token: Option<PathBuf>) -> Telemetry {
        Telemetry { db, do_token, status: Mutex::new(Status::default()), do_cache: Mutex::new(DoCache::default()), do_fetch: Mutex::new(()) }
    }

    fn status_json(&self) -> Value {
        let s = self.status.lock().unwrap_or_else(|e| e.into_inner()).clone();
        json!({"ncpu": s.ncpu, "phase": s.phase, "filesDone": s.files_done, "filesTotal": s.files_total, "error": s.error, "upto": s.upto, "doConfigured": self.do_token.is_some()})
    }

    pub fn query(&self, range: &str) -> Result<Value, String> {
        let secs = range_secs(range).ok_or_else(|| "unknown range".to_string())?;
        let now = timeutil::now() as i64;
        self.query_at(secs, now).map(|mut v| {
            v["range"] = json!(range);
            v
        })
    }

    pub fn query_at(&self, secs: i64, now: i64) -> Result<Value, String> {
        let step = ((secs / 60 + MAX_BUCKETS - 1) / MAX_BUCKETS).max(1) * 60;
        let to = now - now.rem_euclid(step) + step;
        let nb = ((secs + step - 1) / step).max(1);
        let from = to - nb * step;
        let nbu = nb as usize;
        let mut base = json!({"ok": true, "now": now, "from": from, "step": step, "n": nb, "status": self.status_json()});
        if !self.db.is_file() {
            base["series"] = json!({});
            base["sites"] = json!({"top": [], "series": {}, "table": []});
            base["errors"] = json!({"top": [], "series": {}, "table": []});
            return Ok(base);
        }
        let c = Connection::open_with_flags(&self.db, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX).map_err(|e| e.to_string())?;
        c.busy_timeout(Duration::from_secs(5)).map_err(|e| e.to_string())?;
        let mut data: HashMap<String, Vec<Option<Bucket>>> = HashMap::new();
        {
            let mut st = c
                .prepare("SELECT k.name, (p.ts - ?1) / ?3 AS b, sum(p.v), count(*), max(p.v) FROM pts p JOIN keys k ON k.id = p.kid WHERE p.ts >= ?1 AND p.ts < ?2 GROUP BY p.kid, b")
                .map_err(|e| e.to_string())?;
            let rows = st
                .query_map(params![from, to, step], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, f64>(2)?, r.get::<_, f64>(3)?, r.get::<_, f64>(4)?)))
                .map_err(|e| e.to_string())?;
            for r in rows {
                let (name, b, sum, cnt, max) = r.map_err(|e| e.to_string())?;
                if b < 0 || b >= nb {
                    continue;
                }
                let v = data.entry(name).or_insert_with(|| (0..nbu).map(|_| None).collect());
                v[b as usize] = Some(Bucket { sum, cnt, max });
            }
        }
        let first: Option<i64> = c.query_row("SELECT min(ts) FROM pts", [], |r| r.get(0)).optional().map_err(|e| e.to_string())?.flatten();
        let cov: Vec<f64> = match data.get("log.lines") {
            Some(v) => v.iter().map(|b| b.as_ref().map(|b| b.cnt).unwrap_or(0.0)).collect(),
            None => vec![0.0; nbu],
        };
        let series_of = |name: &str, v: Option<&Vec<Option<Bucket>>>| -> Vec<Value> {
            let a = agg_of(name);
            (0..nbu)
                .map(|i| {
                    let b = v.and_then(|v| v[i].as_ref());
                    match a {
                        Agg::Avg => b.map(|b| round3(b.sum / b.cnt.max(1.0))).unwrap_or(Value::Null),
                        Agg::Max => b.map(|b| round3(b.max)).unwrap_or(Value::Null),
                        Agg::Sum => {
                            if cov[i] > 0.0 {
                                round3(b.map(|b| b.sum).unwrap_or(0.0) / cov[i])
                            } else {
                                Value::Null
                            }
                        }
                    }
                })
                .collect()
        };
        let mut series = Map::new();
        let mut names: Vec<&String> = data.keys().filter(|k| !k.starts_with("site.") && !k.starts_with("err:")).collect();
        names.sort();
        for n in names {
            series.insert(n.clone(), Value::Array(series_of(n, data.get(n))));
        }
        let total = |k: &str| data.get(k).map(|v| v.iter().flatten().map(|b| b.sum).sum::<f64>()).unwrap_or(0.0);
        let mut sites: Vec<(String, f64, f64, f64)> = data
            .keys()
            .filter_map(|k| k.strip_prefix("site.held:"))
            .map(|s| (s.to_string(), total(&format!("site.held:{}", s)), total(&format!("site.wait:{}", s)), total(&format!("site.n:{}", s))))
            .collect();
        sites.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
        let site_keys: Vec<String> = sites.iter().map(|s| format!("site.held:{}", s.0)).collect();
        let (site_top, site_series) = top_series(&data, &site_keys, &series_of, nbu, &cov);
        let mut errs: Vec<(String, f64)> = data.keys().filter(|k| k.starts_with("err:")).map(|k| (k.clone(), total(k))).collect();
        errs.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
        let err_keys: Vec<String> = errs.iter().map(|e| e.0.clone()).collect();
        let (err_top, err_series) = top_series(&data, &err_keys, &series_of, nbu, &cov);
        let mut totals = Map::new();
        for k in data.keys().filter(|k| !k.starts_with("site.") && !k.starts_with("err:") && agg_of(k) == Agg::Sum) {
            totals.insert(k.clone(), round3(total(k)));
        }
        base["first"] = json!(first);
        base["covered"] = json!(cov.iter().sum::<f64>());
        base["totals"] = Value::Object(totals);
        base["series"] = Value::Object(series);
        base["sites"] = json!({
            "top": site_top.iter().map(|k| k.trim_start_matches("site.held:")).collect::<Vec<_>>(),
            "series": Value::Object(rename(site_series, "site.held:")),
            "table": sites.iter().take(30).map(|s| json!({"site": s.0, "held": s.1.round(), "waited": s.2.round(), "n": s.3.round()})).collect::<Vec<_>>(),
        });
        base["errors"] = json!({
            "top": err_top.iter().map(|k| k.trim_start_matches("err:")).collect::<Vec<_>>(),
            "series": Value::Object(rename(err_series, "err:")),
            "table": errs.iter().take(40).map(|e| json!({"type": e.0.trim_start_matches("err:"), "count": e.1.round()})).collect::<Vec<_>>(),
        });
        Ok(base)
    }
}

fn rename(m: Map<String, Value>, prefix: &str) -> Map<String, Value> {
    m.into_iter().map(|(k, v)| (k.strip_prefix(prefix).map(str::to_string).unwrap_or(k), v)).collect()
}

fn top_series(
    data: &HashMap<String, Vec<Option<Bucket>>>,
    keys: &[String],
    series_of: &dyn Fn(&str, Option<&Vec<Option<Bucket>>>) -> Vec<Value>,
    nbu: usize,
    cov: &[f64],
) -> (Vec<String>, Map<String, Value>) {
    let mut out = Map::new();
    let top: Vec<String> = keys.iter().take(TOP).cloned().collect();
    for k in &top {
        out.insert(k.clone(), Value::Array(series_of(k, data.get(k))));
    }
    if keys.len() > TOP {
        let mut other = vec![0.0f64; nbu];
        for k in &keys[TOP..] {
            if let Some(v) = data.get(k) {
                for (i, b) in v.iter().enumerate() {
                    if let Some(b) = b {
                        other[i] += b.sum;
                    }
                }
            }
        }
        let vals: Vec<Value> = (0..nbu).map(|i| if cov[i] > 0.0 { round3(other[i] / cov[i]) } else { Value::Null }).collect();
        out.insert("other".into(), Value::Array(vals));
    }
    let mut names = top;
    if keys.len() > TOP {
        names.push("other".into());
    }
    (names, out)
}

fn read_token(p: &Path) -> Result<String, String> {
    let md = std::fs::metadata(p).map_err(|_| "the DigitalOcean token file cannot be read".to_string())?;
    if !md.is_file() {
        return Err("the DigitalOcean token file is not a regular file".into());
    }
    if md.permissions().mode() & 0o077 != 0 {
        return Err("the DigitalOcean token file must be private to its owner (chmod 600)".into());
    }
    if md.uid() != unsafe { libc::geteuid() } {
        return Err("the DigitalOcean token file must belong to the user running t2r-admin".into());
    }
    let s = std::fs::read_to_string(p).map_err(|_| "the DigitalOcean token file cannot be read".to_string())?;
    let t = s.trim();
    if t.len() < 20 || t.len() > 512 || !t.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-') {
        return Err("the DigitalOcean token file does not hold a token".into());
    }
    Ok(t.to_string())
}

fn do_get(agent: &ureq::Agent, tok: &str, path: &str) -> Result<Value, String> {
    let r = agent.get(&format!("https://api.digitalocean.com{}", path)).set("Authorization", &format!("Bearer {}", tok)).call();
    match r {
        Ok(resp) => {
            let s = resp.into_string().map_err(|_| "DigitalOcean sent an unreadable answer".to_string())?;
            serde_json::from_str(&s).map_err(|_| "DigitalOcean sent an unreadable answer".to_string())
        }
        Err(ureq::Error::Status(401, _)) | Err(ureq::Error::Status(403, _)) => Err("DigitalOcean refused the token (it needs read access to droplets and monitoring)".into()),
        Err(ureq::Error::Status(429, _)) => Err("DigitalOcean rate limit reached, try again in a minute".into()),
        Err(ureq::Error::Status(c, _)) => Err(format!("DigitalOcean answered HTTP {}", c)),
        Err(e) => Err(format!("DigitalOcean unreachable ({})", e.kind())),
    }
}

pub fn do_results(v: &Value) -> Vec<(Map<String, Value>, Vec<(i64, f64)>)> {
    let mut out = Vec::new();
    for r in v.pointer("/data/result").and_then(Value::as_array).into_iter().flatten() {
        let metric = r.get("metric").and_then(Value::as_object).cloned().unwrap_or_default();
        let mut pts = Vec::new();
        for p in r.get("values").and_then(Value::as_array).into_iter().flatten() {
            let Some(a) = p.as_array() else { continue };
            let t = a.first().and_then(|x| x.as_i64().or_else(|| x.as_f64().map(|f| f as i64)));
            let val = a.get(1).and_then(|x| x.as_str().and_then(|s| s.parse::<f64>().ok()).or_else(|| x.as_f64()));
            if let (Some(t), Some(val)) = (t, val) {
                if val.is_finite() {
                    pts.push((t, val));
                }
            }
        }
        pts.sort_by_key(|p| p.0);
        out.push((metric, pts));
    }
    out
}

pub fn do_cpu_pct(v: &Value) -> Vec<(i64, f64)> {
    let mut by_t: BTreeMap<i64, (f64, f64)> = BTreeMap::new();
    for (m, pts) in do_results(v) {
        let idle = m.get("mode").and_then(Value::as_str) == Some("idle");
        for (t, x) in pts {
            let e = by_t.entry(t).or_insert((0.0, 0.0));
            e.0 += x;
            if idle {
                e.1 += x;
            }
        }
    }
    let pts: Vec<(i64, (f64, f64))> = by_t.into_iter().collect();
    pts.windows(2)
        .filter_map(|w| {
            let (_, (t0, i0)) = w[0];
            let (t, (t1, i1)) = w[1];
            let dt = t1 - t0;
            let di = i1 - i0;
            (dt > 0.0 && di >= 0.0).then(|| (t, ((1.0 - di / dt) * 100.0).clamp(0.0, 100.0)))
        })
        .collect()
}

fn ratio_pct(num: &Value, den: &Value, used: bool, pick: impl Fn(&Map<String, Value>) -> bool) -> Vec<(i64, f64)> {
    let first = |v: &Value| {
        let rs = do_results(v);
        let i = rs.iter().position(|(m, _)| pick(m)).unwrap_or(0);
        rs.into_iter().nth(i).map(|(_, p)| p).unwrap_or_default()
    };
    let n = first(num);
    let d: BTreeMap<i64, f64> = first(den).into_iter().collect();
    n.into_iter()
        .filter_map(|(t, x)| {
            let tot = d.get(&t).copied().or_else(|| d.range(..=t).next_back().map(|e| *e.1)).or_else(|| d.values().next().copied())?;
            (tot > 0.0).then(|| {
                let p = x / tot * 100.0;
                (t, if used { (100.0 - p).clamp(0.0, 100.0) } else { p })
            })
        })
        .collect()
}

fn pts_json(p: &[(i64, f64)]) -> Value {
    Value::Array(p.iter().map(|(t, v)| json!([t, (v * 100.0).round() / 100.0])).collect())
}

impl Telemetry {
    fn droplets(&self, agent: &ureq::Agent, tok: &str) -> Result<Vec<Droplet>, String> {
        let now = timeutil::now();
        if let Some((t, d)) = &self.do_cache.lock().unwrap_or_else(|e| e.into_inner()).droplets {
            if now - t < 600.0 {
                return Ok(d.clone());
            }
        }
        let v = do_get(agent, tok, "/v2/droplets?per_page=200")?;
        let mut out = Vec::new();
        for d in v.get("droplets").and_then(Value::as_array).into_iter().flatten() {
            let Some(id) = d.get("id").and_then(Value::as_u64) else { continue };
            let feats: Vec<&str> = d.get("features").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).collect()).unwrap_or_default();
            out.push(Droplet {
                id,
                name: d.get("name").and_then(Value::as_str).unwrap_or("").chars().take(64).collect(),
                region: d.pointer("/region/slug").and_then(Value::as_str).unwrap_or("").chars().take(16).collect(),
                vcpus: d.get("vcpus").and_then(Value::as_u64).unwrap_or(0),
                memory: d.get("memory").and_then(Value::as_u64).unwrap_or(0),
                disk: d.get("disk").and_then(Value::as_u64).unwrap_or(0),
                monitoring: feats.contains(&"monitoring"),
            });
        }
        out.sort_by(|a, b| a.region.cmp(&b.region).then(a.id.cmp(&b.id)));
        self.do_cache.lock().unwrap_or_else(|e| e.into_inner()).droplets = Some((now, out.clone()));
        Ok(out)
    }

    pub fn do_query(&self, range: &str) -> Result<Value, String> {
        let secs = range_secs(range).ok_or_else(|| "unknown range".to_string())?;
        let Some(tf) = &self.do_token else {
            return Ok(json!({"ok": false, "configured": false, "error": "DigitalOcean graphs are off: start t2r-admin with --do-token-file <file> (a read-only token, chmod 600, outside the repository)"}));
        };
        let fresh = |c: &DoCache| c.metrics.get(range).filter(|(t, _)| timeutil::now() - t < 120.0).map(|(_, v)| v.clone());
        if let Some(v) = fresh(&self.do_cache.lock().unwrap_or_else(|e| e.into_inner())) {
            return Ok(v);
        }
        let _g = self.do_fetch.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(v) = fresh(&self.do_cache.lock().unwrap_or_else(|e| e.into_inner())) {
            return Ok(v);
        }
        let tok = match read_token(tf) {
            Ok(t) => t,
            Err(e) => return Ok(json!({"ok": false, "configured": true, "error": e})),
        };
        let agent = ureq::AgentBuilder::new().timeout(Duration::from_secs(15)).user_agent("t2r-admin").build();
        let drops = match self.droplets(&agent, &tok) {
            Ok(d) => d,
            Err(e) => return Ok(json!({"ok": false, "configured": true, "error": e})),
        };
        let end = timeutil::now() as i64;
        let start = end - secs;
        const METRICS: [&str; 9] = [
            "cpu",
            "load_1",
            "memory_available",
            "memory_total",
            "bandwidth?interface=public&direction=inbound",
            "bandwidth?interface=public&direction=outbound",
            "filesystem_free",
            "filesystem_size",
            "load_5",
        ];
        let jobs: Vec<(usize, usize)> = drops.iter().enumerate().filter(|(_, d)| d.monitoring).flat_map(|(i, _)| (0..METRICS.len()).map(move |m| (i, m))).collect();
        let results: Vec<((usize, usize), Result<Value, String>)> = std::thread::scope(|sc| {
            let hs: Vec<_> = jobs
                .iter()
                .map(|&(i, m)| {
                    let (agent, tok, d) = (&agent, &tok, &drops[i]);
                    sc.spawn(move || {
                        let metric = METRICS[m];
                        let sep = if metric.contains('?') { '&' } else { '?' };
                        let path = format!("/v2/monitoring/metrics/droplet/{}{}host_id={}&start={}&end={}", metric, sep, d.id, start, end);
                        ((i, m), do_get(agent, tok, &path))
                    })
                })
                .collect();
            hs.into_iter().filter_map(|h| h.join().ok()).collect()
        });
        let mut per: HashMap<(usize, usize), Value> = HashMap::new();
        let mut errs: HashMap<usize, String> = HashMap::new();
        for ((i, m), r) in results {
            match r {
                Ok(v) => {
                    per.insert((i, m), v);
                }
                Err(e) => {
                    errs.entry(i).or_insert(e);
                }
            }
        }
        let null = Value::Null;
        let mut out = Vec::new();
        for (i, d) in drops.iter().enumerate() {
            let g = |m: usize| per.get(&(i, m)).unwrap_or(&null);
            let first_pts = |m: usize| do_results(g(m)).into_iter().next().map(|(_, p)| p).unwrap_or_default();
            let root = |m: &Map<String, Value>| m.get("mountpoint").and_then(Value::as_str) == Some("/");
            let mut o = json!({
                "id": d.id.to_string(),
                "name": d.name,
                "region": d.region,
                "vcpus": d.vcpus,
                "memoryMb": d.memory,
                "diskGb": d.disk,
                "monitoring": d.monitoring,
                "error": errs.get(&i).cloned().unwrap_or_default(),
            });
            if d.monitoring {
                o["cpu"] = pts_json(&do_cpu_pct(g(0)));
                o["load1"] = pts_json(&first_pts(1));
                o["load5"] = pts_json(&first_pts(8));
                o["mem"] = pts_json(&ratio_pct(g(2), g(3), true, |_| true));
                o["rx"] = pts_json(&first_pts(4));
                o["tx"] = pts_json(&first_pts(5));
                o["disk"] = pts_json(&ratio_pct(g(6), g(7), true, root));
            }
            out.push(o);
        }
        let v = json!({"ok": true, "configured": true, "range": range, "from": start, "to": end, "droplets": out});
        if errs.is_empty() {
            self.do_cache.lock().unwrap_or_else(|e| e.into_inner()).metrics.insert(range.to_string(), (timeutil::now(), v.clone()));
        }
        Ok(v)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parsed(body: &str) -> HashMap<String, f64> {
        let mut m = HashMap::new();
        parse_body(body, &mut |k, v| {
            *m.entry(k.to_string()).or_insert(0.0) += v;
        });
        m
    }

    #[test]
    fn status_and_mem() {
        let m = parsed("STATUS online=185 queue=17 matches=10 polls=4050 tcp=307 roreads=162127388/930 abandoned=94");
        assert_eq!(m.get("players"), Some(&185.0));
        assert_eq!(m.get("queue"), Some(&17.0));
        assert_eq!(m.get("matches"), Some(&10.0));
        assert_eq!(m.get("tcp"), Some(&307.0));
        let m = parsed("MEM heap 152 MB sqlite 4 MB (high 14 MB) rss 317 MB anon 305 MB threads 317 trimmed");
        assert_eq!(m.get("mem.rss"), Some(&317.0));
        assert_eq!(m.get("mem.heap"), Some(&152.0));
        assert_eq!(m.get("mem.sqlite"), Some(&4.0));
        assert_eq!(m.get("mem.threads"), Some(&317.0));
    }

    #[test]
    fn dblock() {
        let m = parsed(r"DB-LOCK 61 s: 373 locks held 4214 ms (7%) waited 1397 ms | src\d\clan.rs:1042 n=19 held 2144 ms max 217 ms waited 19 ms | src\..\private\hwid.rs:229 n=15 held 55 ms max 9 ms waited 0 ms | bad site n=1 held 5 ms");
        assert_eq!(m.get("db.locks"), Some(&373.0));
        assert_eq!(m.get("db.held_ms"), Some(&4214.0));
        assert_eq!(m.get("db.waited_ms"), Some(&1397.0));
        assert_eq!(m.get("db.held_pct"), Some(&7.0));
        assert_eq!(m.get("site.held:clan.rs:1042"), Some(&2144.0));
        assert_eq!(m.get("site.wait:clan.rs:1042"), Some(&19.0));
        assert_eq!(m.get("site.n:clan.rs:1042"), Some(&19.0));
        assert_eq!(m.get("site.held:private/hwid.rs:229"), Some(&55.0));
        assert_eq!(m.keys().filter(|k| k.starts_with("site.")).count(), 6);
        let m = parsed(r"DB-WAIT 7097 ms src\d\clan.rs:379 tcp");
        assert_eq!(m.get("db.slow_waits"), Some(&1.0));
        assert_eq!(m.get("db.waits_6s"), Some(&1.0));
        assert_eq!(m.get("db.wait_max"), Some(&7097.0));
        let m = parsed(r"DB-HOLD 2005 ms src\d\clan.rs:991 tcp");
        assert_eq!(m.get("db.slow_holds"), Some(&1.0));
        assert_eq!(m.get("db.hold_max"), Some(&2005.0));
    }

    #[test]
    fn perf() {
        let m = parsed("PERF Some Name stalls>=250ms 6 >=1s 1 worst 2321 ms avg frame 23.8 ms  -> host penalty 40 ms");
        assert_eq!(m.get("perf.reports"), Some(&1.0));
        assert_eq!(m.get("perf.stalls250"), Some(&6.0));
        assert_eq!(m.get("perf.stalls1s"), Some(&1.0));
        assert_eq!(m.get("perf.worst"), Some(&2321.0));
        assert_eq!(m.get("perf.frame"), Some(&23.8));
        assert_eq!(m.get("perf.penalized"), Some(&1.0));
        assert_eq!(m.get("perf.vram"), None);
        let m = parsed("PERF x stalls>=250ms 0 >=1s 0 worst 0 ms avg frame 0.0 ms vram-over -> host penalty 0 ms");
        assert_eq!(m.get("perf.vram"), Some(&1.0));
        assert_eq!(m.get("perf.frame"), None);
        assert_eq!(m.get("perf.penalized"), None);
    }

    #[test]
    fn errors() {
        assert_eq!(err_key("TCP 10.0.0.1:5000 (3) ERR Connection reset by peer (os error 104)").as_deref(), Some("err:TCP reset"));
        assert_eq!(err_key("TCP 10.0.0.1:5000 (3) ERR timed out").as_deref(), Some("err:TCP timed out"));
        assert_eq!(err_key("jip: START-MATCH ERR Somebody OSError('send failed: Broken pipe (os error 32)')").as_deref(), Some("err:START-MATCH broken pipe"));
        assert_eq!(err_key("PING-LOC fra PING-LOC ERR Player Name OSError('connection closed')").as_deref(), Some("err:PING-LOC closed"));
        assert_eq!(err_key("STATUS-ERR write failed").as_deref(), Some("err:STATUS other"));
        assert_eq!(err_key("SESSION conn closed Some Body after 12 s: error send failed: Broken pipe").as_deref(), Some("err:SESSION broken pipe"));
        assert_eq!(err_key("SESSION conn closed Some Body after 12 s: eof"), None);
        assert_eq!(err_key("EVT timeout 0a1b session socket lost 30 s").as_deref(), Some("err:EVT socket lost"));
        assert_eq!(err_key("EVT load-timeout 0a1b not loaded after 90 s: x").as_deref(), Some("err:EVT load timeout"));
        assert_eq!(err_key("CHAT someone: ERR lol"), None);
        assert_eq!(err_key("CLAN saved 3 rows"), None);
        assert_eq!(err_key("jip: SOMEONE ERR x").as_deref(), Some("err:jip other"));
        let k = err_key("TCP 1.2.3.4:5 (1) ERR SecretName connection reset").unwrap_or_default();
        assert!(!k.contains("SecretName"));
    }

    #[test]
    fn sites() {
        assert_eq!(site_name(r"src\d\teams.rs:1188").as_deref(), Some("teams.rs:1188"));
        assert_eq!(site_name("src/../private/hwid.rs:229").as_deref(), Some("private/hwid.rs:229"));
        assert_eq!(site_name("Player:12"), Some("Player:12".into()));
        assert_eq!(site_name("a b:1"), None);
        assert_eq!(site_name("x.rs:abc"), None);
    }

    #[test]
    fn clock_wraps_midnight() {
        let mut c = Clock::from_header("# daemon log continued Mon Nov 30 23:58:10 2026").expect("header");
        let a = c.at(23, 59, 30);
        let b = c.at(0, 0, 30);
        assert_eq!(b - a, 60);
        let mut c = Clock::from_end(timeutil::mktime(2026, 12, 1, 0, 5, 0));
        let t = c.at(23, 59, 0);
        assert_eq!(t, timeutil::mktime(2026, 11, 30, 23, 59, 0) as i64);
        assert_eq!(hms(b"[09:06:43] TCP x"), Some((9, 6, 43)));
        assert_eq!(hms(b"[9:06:43] TCP x"), None);
        assert_eq!(hms(b"[25:06:43] TCP x"), None);
    }

    #[test]
    fn minutes_combine() {
        let mut m = Minutes::default();
        let mut f = Feed { clock: None, end: 0.0, skip: 0, acc: &mut m };
        let log = b"# daemon log continued Tue Dec  1 09:06:43 2026\n[09:06:50] STATUS online=10 queue=0\n[09:07:00] STATUS online=20 queue=2\n[09:07:10] STATUS online=30 queue=4\n[09:07:20] DB-WAIT 2500 ms src\\d\\x.rs:1 tcp\n[09:07:30] DB-WAIT 7500 ms src\\d\\x.rs:1 tcp\n[09:07:40] TCP 1.2.3.4:5 (1) ERR timed out\n[09:08:00] STATUS online=5\n[09:08:01] partial";
        let used = f.read(&mut &log[..], true);
        assert_eq!(used as usize, log.len() - b"[09:08:01] partial".len());
        let t0 = timeutil::mktime(2026, 12, 1, 9, 7, 0) as i64;
        let rows = m.take_before(t0 + 60);
        assert_eq!(rows.len(), 2);
        let (t, kv) = &rows[1];
        assert_eq!(*t, t0);
        let g = |k: &str| kv.iter().find(|(n, _)| n == k).map(|(_, v)| *v);
        assert_eq!(g("players"), Some(25.0));
        assert_eq!(g("players_max"), Some(30.0));
        assert_eq!(g("queue"), Some(3.0));
        assert_eq!(g("db.slow_waits"), Some(2.0));
        assert_eq!(g("db.waits_6s"), Some(1.0));
        assert_eq!(g("db.wait_max"), Some(7500.0));
        assert_eq!(g("err:TCP timed out"), Some(1.0));
        assert_eq!(g("log.lines"), Some(5.0));
        assert_eq!(m.last(), Some(t0 + 60));
    }

    #[test]
    fn proc_parsers() {
        let (t, i, w, s, n) = proc_cpu("cpu  100 0 50 800 20 0 5 25 0 0\ncpu0 1 2 3 4 5 6 7 8\ncpu1 1 2 3 4 5 6 7 8\nintr 1").expect("cpu");
        assert_eq!((t, i, w, s, n), (1000, 800, 20, 25, 2));
        let m = proc_mem("MemTotal:        8000 kB\nMemAvailable:    2000 kB\n");
        assert_eq!(m.get("MemAvailable"), Some(&2000.0));
        let dev = "Inter-|   Receive\n face |bytes\n    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n  eth0: 1000 10 0 0 0 0 0 0 3000 20 0 0 0 0 0 0\n  eth1: 5 1 0 0 0 0 0 0 7 1 0 0 0 0 0 0\n";
        assert_eq!(proc_net(dev), (1005, 3007));
    }

    #[test]
    fn do_parsing() {
        let cpu = json!({"data": {"result": [
            {"metric": {"mode": "idle"}, "values": [[100, "50"], [160, "80"]]},
            {"metric": {"mode": "user"}, "values": [[100, "50"], [160, "80"]]}
        ]}});
        assert_eq!(do_cpu_pct(&cpu), vec![(160, 50.0)]);
        let avail = json!({"data": {"result": [{"metric": {}, "values": [[100, "2"], [160, "6"]]}]}});
        let total = json!({"data": {"result": [{"metric": {}, "values": [[100, "8"]]}]}});
        assert_eq!(ratio_pct(&avail, &total, true, |_| true), vec![(100, 75.0), (160, 25.0)]);
    }

    #[test]
    fn token_file_checks() {
        let dir = std::env::temp_dir().join(format!("t2r-tel-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let p = dir.join("tok");
        std::fs::write(&p, "test_token_0123456789abcdef0123\n").expect("write");
        std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o644)).expect("chmod");
        assert!(read_token(&p).unwrap_err().contains("chmod 600"));
        std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o600)).expect("chmod");
        assert_eq!(read_token(&p).as_deref(), Ok("test_token_0123456789abcdef0123"));
        std::fs::write(&p, "not a token\r\nX-Evil: 1").expect("write");
        assert!(read_token(&p).is_err());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn store_and_query() {
        let dir = std::env::temp_dir().join(format!("t2r-telq-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let db = dir.join("tel.db");
        let _ = std::fs::remove_file(&db);
        let mut st = Store::open(&db).expect("open");
        let now = 1_800_000_000i64 - 1_800_000_000i64.rem_euclid(60);
        let mut rows: MinuteRows = Vec::new();
        for i in 0..60 {
            let t = now - 3600 + i * 60;
            let mut kv = vec![("log.lines".to_string(), 100.0), ("players".to_string(), i as f64), ("db.wait_max".to_string(), (i * 10) as f64)];
            if i % 2 == 0 {
                kv.push(("err:TCP reset".to_string(), 4.0));
            }
            for s in 0..10 {
                kv.push((format!("site.held:s{}.rs:1", s), (s + 1) as f64));
            }
            rows.push((t, kv));
        }
        st.write(&rows, Some(now)).expect("write");
        assert_eq!(st.meta_i64("upto"), now);
        let tel = Telemetry::new(db.clone(), None);
        let v = tel.query_at(3600, now - 1).expect("query");
        assert_eq!(v["step"], json!(60));
        assert_eq!(v["n"], json!(60));
        let p = v["series"]["players"].as_array().expect("players");
        assert_eq!(p.len(), 60);
        assert_eq!(p[0], json!(0.0));
        assert_eq!(p[59], json!(59.0));
        let e = v["errors"]["series"]["TCP reset"].as_array().expect("errs");
        assert_eq!(e[0], json!(4.0));
        assert_eq!(e[1], json!(0.0));
        assert_eq!(v["errors"]["table"][0]["count"], json!(120.0));
        assert_eq!(v["covered"], json!(60.0));
        assert_eq!(v["totals"]["log.lines"], json!(6000.0));
        assert_eq!(v["sites"]["top"].as_array().map(|a| a.len()), Some(TOP + 1));
        assert_eq!(v["sites"]["top"][0], json!("s9.rs:1"));
        assert!(v["sites"]["series"]["other"].is_array());
        let v = tel.query_at(86400, now - 1).expect("query");
        assert_eq!(v["step"], json!(240));
        let m = v["series"]["db.wait_max"].as_array().expect("max");
        assert!(m.iter().any(|x| *x == json!(590.0)));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
