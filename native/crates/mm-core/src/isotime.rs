//! `datetime.fromisoformat` (CPython 3.11 and later) and the UTC text forms built from it.

const US_PER_SEC: i64 = 1_000_000;
const US_PER_DAY: i64 = 86_400 * US_PER_SEC;

/// A parsed ISO-8601 datetime.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IsoDateTime {
    /// Microseconds since the epoch, reading a value without an offset as UTC.
    pub utc_us: i64,
    pub naive: bool,
    /// Of the local time it was written in, in microseconds.
    offset_us: i64,
}

impl IsoDateTime {
    /// `isoformat()`, once a value without an offset is taken for UTC.
    pub fn isoformat(&self) -> String {
        let local = utc_isoformat(self.utc_us + self.offset_us);
        let abs = self.offset_us.abs();
        let (secs, us) = (abs / US_PER_SEC, abs % US_PER_SEC);
        let mut out = local[..local.len() - 6].to_owned();
        out.push(if self.offset_us < 0 { '-' } else { '+' });
        out += &format!("{:02}:{:02}", secs / 3600, secs / 60 % 60);
        if secs % 60 != 0 || us != 0 {
            out += &format!(":{:02}", secs % 60);
        }
        if us != 0 {
            out += &format!(".{us:06}");
        }
        out
    }
}

/// Days since 1970-01-01 of a proleptic Gregorian date.
pub fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    era * 146_097 + (yoe * 365 + yoe / 4 - yoe / 100 + doy) - 719_468
}

/// The inverse of [`days_from_civil`].
pub fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (
        yoe + era * 400 + i64::from(m <= 2),
        m,
        doy - (153 * mp + 2) / 5 + 1,
    )
}

fn is_leap(y: i64) -> bool {
    y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
}

fn days_in_month(y: i64, m: i64) -> i64 {
    match m {
        2 => 28 + i64::from(is_leap(y)),
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

/// A valid calendar date as days since the epoch.
pub fn checked_date(y: i64, m: i64, d: i64) -> Option<i64> {
    ((1..=9999).contains(&y) && (1..=12).contains(&m) && (1..=days_in_month(y, m)).contains(&d))
        .then(|| days_from_civil(y, m, d))
}

/// `n` digits at `at`; reading past the end is reading the C string's terminator.
fn digits(s: &[u8], at: &mut usize, n: usize) -> Option<i64> {
    let run = s.get(*at..*at + n)?;
    *at += n;
    run.iter().try_fold(0, |v, b| {
        b.is_ascii_digit().then(|| v * 10 + i64::from(b - b'0'))
    })
}

fn byte(s: &[u8], at: usize) -> u8 {
    s.get(at).copied().unwrap_or(0)
}

fn separator(s: &[u8]) -> Option<usize> {
    let len = s.len();
    if len == 7 {
        return Some(7);
    }
    if s[4] == b'-' {
        if s[5] != b'W' {
            return Some(10);
        }
        if len > 8 && s[8] == b'-' {
            if len == 9 {
                return None;
            }
            // YYYY-Www-## is read as a date, a separator and a two-digit time.
            return Some(if len > 10 && s[10].is_ascii_digit() {
                8
            } else {
                10
            });
        }
        return Some(8);
    }
    if s[4] != b'W' {
        return Some(8);
    }
    let run = s[7..].iter().take_while(|b| b.is_ascii_digit()).count() + 7;
    Some(match run {
        r if r < 9 => r,
        r if r % 2 == 0 => 7,
        _ => 8,
    })
}

/// `parse_isoformat_date` over the first `len` bytes.
fn date(s: &[u8], len: usize) -> Option<i64> {
    let mut at = 0;
    let year = digits(s, &mut at, 4)?;
    let dashed = byte(s, at) == b'-';
    at += usize::from(dashed);
    if byte(s, at) == b'W' {
        at += 1;
        let week = digits(s, &mut at, 2)?;
        let mut day = 1;
        if at < len {
            if dashed {
                if byte(s, at) != b'-' {
                    return None;
                }
                at += 1;
            }
            day = digits(s, &mut at, 1)?;
        }
        return iso_week(year, week, day);
    }
    let month = digits(s, &mut at, 2)?;
    if dashed {
        if byte(s, at) != b'-' {
            return None;
        }
        at += 1;
    }
    let day = digits(s, &mut at, 2)?;
    if at != len {
        return None;
    }
    checked_date(year, month, day)
}

fn iso_week(year: i64, week: i64, day: i64) -> Option<i64> {
    if !(1..=9999).contains(&year) || !(1..=7).contains(&day) {
        return None;
    }
    let jan1 = days_from_civil(year, 1, 1);
    let weekday = (jan1 + 3).rem_euclid(7); // Monday is 0.
    let long = weekday == 3 || (weekday == 2 && is_leap(year));
    if !((1..=52).contains(&week) || (week == 53 && long)) {
        return None;
    }
    let monday = jan1 - weekday + if weekday > 3 { 7 } else { 0 };
    let days = monday + (week - 1) * 7 + day - 1;
    (1..=9999)
        .contains(&civil_from_days(days).0)
        .then_some(days)
}

/// `parse_hh_mm_ss_ff` over `s[at..end]`: `[h, m, s, us]`, and whether text was left over. What
/// it takes for left over beside an offset is ignored by its caller, so `01:02:03xZ` parses.
fn clock(s: &[u8], mut at: usize, end: usize) -> Option<([i64; 4], bool)> {
    let mut out = [0; 4];
    let mut colons = true;
    for i in 0..3 {
        out[i] = digits(s, &mut at, 2)?;
        let c = byte(s, at);
        at += 1;
        if i == 0 {
            colons = c == b':';
        }
        if at >= end {
            return Some((out, c != 0));
        }
        match c {
            b':' if colons => {}
            b'.' | b',' => break,
            _ if !colons => at -= 1,
            _ => return None,
        }
    }
    let width = (end - at).min(6);
    out[3] = digits(s, &mut at, width)?;
    for _ in width..6 {
        out[3] *= 10;
    }
    while byte(s, at).is_ascii_digit() {
        at += 1;
    }
    Some((out, byte(s, at) != 0))
}

/// `datetime.fromisoformat`; `None` where it raises `ValueError`.
pub fn parse_iso(text: &str) -> Option<IsoDateTime> {
    let s = text.as_bytes();
    if s.len() < 7 {
        return None;
    }
    let at = separator(s)?;
    let day = date(s, at)?;
    if at >= s.len() {
        return Some(IsoDateTime {
            utc_us: day * US_PER_DAY,
            naive: true,
            offset_us: 0,
        });
    }
    // Any one character may separate the date from the time.
    let from = at + text.get(at..)?.chars().next()?.len_utf8();
    if from >= s.len() {
        return None;
    }
    let tz_at = (from..s.len()).find(|i| matches!(s[*i], b'+' | b'-' | b'Z'));
    let ([h, m, sec, us], left_over) = clock(s, from, tz_at.unwrap_or(s.len()))?;
    let (offset, naive) = match tz_at {
        None if left_over => return None,
        None => (0, true),
        Some(i) if s[i] == b'Z' => {
            if i + 1 != s.len() {
                return None;
            }
            (0, false)
        }
        Some(i) => {
            let ([oh, om, os, ous], left_over) = clock(s, i + 1, s.len())?;
            let whole = (oh * 60 + om) * 60 + os;
            // CPython takes an offset below one second for UTC.
            let total = if whole == 0 {
                0
            } else {
                whole * US_PER_SEC + ous
            };
            if left_over || total >= US_PER_DAY {
                return None;
            }
            (if s[i] == b'-' { -total } else { total }, false)
        }
    };
    // 24:00 is the next midnight only from CPython 3.14 on.
    if h > 23 || m > 59 || sec > 59 {
        return None;
    }
    let local = day * US_PER_DAY + ((h * 60 + m) * 60 + sec) * US_PER_SEC + us;
    Some(IsoDateTime {
        utc_us: local - offset,
        naive,
        offset_us: offset,
    })
}

/// `datetime.isoformat(timespec="auto")` of a UTC instant.
pub fn utc_isoformat(us: i64) -> String {
    let base = utc_isoformat_seconds(us.div_euclid(US_PER_SEC));
    match us.rem_euclid(US_PER_SEC) {
        0 => base,
        frac => format!("{}.{frac:06}+00:00", &base[..base.len() - 6]),
    }
}

/// `datetime.isoformat(timespec="seconds")` of a UTC instant.
pub fn utc_isoformat_seconds(secs: i64) -> String {
    let (y, m, d) = civil_from_days(secs.div_euclid(86_400));
    let t = secs.rem_euclid(86_400);
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}+00:00",
        t / 3600,
        t / 60 % 60,
        t % 60
    )
}

/// `timedelta.total_seconds()` of a microsecond count: a correctly rounded division.
pub fn total_seconds(us: i64) -> f64 {
    const EXACT: i64 = 1 << 53;
    if (-EXACT..=EXACT).contains(&us) {
        return us as f64 / 1e6;
    }
    let sign = if us < 0 { "-" } else { "" };
    let abs = us.unsigned_abs();
    format!("{sign}{}.{:06}", abs / 1_000_000, abs % 1_000_000)
        .parse()
        .unwrap_or(f64::NAN)
}

/// Seconds since the epoch, now.
pub fn now_unix() -> i64 {
    now_us().div_euclid(US_PER_SEC)
}

/// Microseconds since the epoch, now.
pub fn now_us() -> i64 {
    match std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH) {
        Ok(d) => d.as_micros() as i64,
        Err(e) => -(e.duration().as_micros() as i64),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trips() {
        for us in [0, 1, -1, 1_767_225_600_123_456, 253_402_300_799_999_999] {
            assert_eq!(parse_iso(&utc_isoformat(us)).map(|t| t.utc_us), Some(us));
        }
    }

    #[test]
    fn shapes() {
        let us = |s| parse_iso(s).map(|t| (utc_isoformat(t.utc_us), t.naive));
        assert_eq!(
            us("2026-01-01T09:00:00+09:00"),
            Some(("2026-01-01T00:00:00+00:00".into(), false))
        );
        assert_eq!(
            us("2026-01-01"),
            Some(("2026-01-01T00:00:00+00:00".into(), true))
        );
        assert_eq!(us("2026-W01-4"), us("2026-01-01"));
        assert_eq!(us("20260101T0102"), us("2026-01-01T01:02"));
        for bad in [
            "",
            "2026",
            "2026-13-01",
            "2026-01-01T25",
            "2026-01-01T01:0",
            "2026-02-30",
            "now",
        ] {
            assert_eq!(us(bad), None, "{bad}");
        }
    }
}
