//! The `datetime` arithmetic the chunkers and the store's stamps need.

use crate::text::decimal;

pub fn is_leap(year: i64) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

pub fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        2 if is_leap(year) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

/// Days from 1970-01-01 in the proleptic Gregorian calendar.
pub fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let m = i64::from(month);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + i64::from(day) - 1;
    era * 146_097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719_468
}

pub fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

const DAY_US: i64 = 86_400_000_000;

/// `utc_stamp(value)`: microseconds since the epoch as `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`.
pub fn utc_stamp(micros: i64) -> String {
    let (year, month, day) = civil_from_days(micros.div_euclid(DAY_US));
    let us = micros.rem_euclid(DAY_US);
    let s = us / 1_000_000;
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{:06}+00:00",
        s / 3600,
        s / 60 % 60,
        s % 60,
        us % 1_000_000
    )
}

pub fn now_micros() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_micros() as i64)
}

fn two_digits(b: &[u8], pos: usize) -> Option<i64> {
    let d = |i: usize| {
        b.get(i)
            .filter(|c| c.is_ascii_digit())
            .map(|c| i64::from(c - b'0'))
    };
    Some(d(pos)? * 10 + d(pos + 1)?)
}

/// `(year, month, day)` of a date part `fromisoformat` accepts.
fn iso_date(b: &[u8]) -> Option<(i64, u32, u32)> {
    let year = two_digits(b, 0)? * 100 + two_digits(b, 2)?;
    let sep = b.get(4) == Some(&b'-');
    let mut pos = 4 + usize::from(sep);
    if b.get(pos) == Some(&b'W') {
        let week = two_digits(b, pos + 1)?;
        pos += 3;
        let mut day = 1;
        if b.len() > pos {
            if (b[pos] == b'-') != sep {
                return None;
            }
            pos += usize::from(sep);
            day = i64::from(b.get(pos).filter(|c| c.is_ascii_digit())? - b'0');
            pos += 1;
        }
        if pos != b.len() || !(1..=9999).contains(&year) || !(1..=7).contains(&day) {
            return None;
        }
        let jan1 = days_from_civil(year, 1, 1);
        let weekday = (jan1 + 3).rem_euclid(7);
        let long = weekday == 3 || (weekday == 2 && is_leap(year));
        if week < 1 || week > 52 + i64::from(long) {
            return None;
        }
        let monday = jan1 - weekday + if weekday > 3 { 7 } else { 0 };
        let (y, m, d) = civil_from_days(monday + (week - 1) * 7 + day - 1);
        return (1..=9999).contains(&y).then_some((y, m, d));
    }
    let month = two_digits(b, pos)?;
    pos += 2;
    if (b.get(pos) == Some(&b'-')) != sep {
        return None;
    }
    pos += usize::from(sep);
    let day = two_digits(b, pos)?;
    if pos + 2 != b.len() || !(1..=9999).contains(&year) || !(1..=12).contains(&month) {
        return None;
    }
    let (month, day) = (month as u32, day as u32);
    (day >= 1 && day <= days_in_month(year, month)).then_some((year, month, day))
}

/// `parse_hh_mm_ss_ff` of `_datetimemodule.c` over `b[from..to]`: the components, and whether
/// something was left. It reads the byte after the range, as the C code does.
fn iso_clock(b: &[u8], from: usize, to: usize) -> Option<([i64; 4], bool)> {
    let mut out = [0; 4];
    let mut pos = from;
    let mut sep = true;
    for comp in 0..3 {
        out[comp] = two_digits(b, pos)?;
        let next = b.get(pos + 2);
        pos += 3;
        if comp == 0 {
            sep = next == Some(&b':');
        }
        if pos >= to {
            return Some((out, next.is_some()));
        }
        match next {
            Some(b':') if sep => {
                if comp == 2 {
                    return None;
                }
            }
            Some(b'.' | b',') => break,
            _ if !sep => pos -= 1,
            _ => return None,
        }
    }
    let n = (to - pos).min(6);
    let digits = b
        .get(pos..pos + n)
        .filter(|d| d.iter().all(u8::is_ascii_digit))?;
    out[3] = digits
        .iter()
        .chain(b"000000")
        .take(6)
        .fold(0, |n, d| n * 10 + i64::from(d - b'0'));
    pos += n;
    while b.get(pos).is_some_and(u8::is_ascii_digit) {
        pos += 1;
    }
    Some((out, pos < b.len()))
}

/// `datetime.fromisoformat(s)` read as UTC when it has no offset, then moved to UTC. `Ok(None)`
/// where Python raises; `Err` where the separator is not ASCII, which this does not reproduce.
pub fn iso_to_utc_micros(s: &str) -> Result<Option<i64>, &'static str> {
    let b = s.as_bytes();
    if b.len() < 7 {
        return Ok(None);
    }
    let digit = |i: usize| b.get(i).is_some_and(u8::is_ascii_digit);
    let split = if b.len() == 7 {
        7
    } else if b[4] == b'-' {
        if b[5] != b'W' {
            10
        } else if b.len() > 8 && b[8] == b'-' {
            if b.len() == 9 {
                return Ok(None);
            }
            if digit(10) { 8 } else { 10 }
        } else {
            8
        }
    } else if b[4] == b'W' {
        let end = (7..b.len()).find(|&i| !digit(i)).unwrap_or(b.len());
        if end < 9 {
            end
        } else if end % 2 == 0 {
            7
        } else {
            8
        }
    } else {
        8
    };
    let Some((year, month, day)) = b.get(..split.min(b.len())).and_then(iso_date) else {
        return Ok(None);
    };
    let days = days_from_civil(year, month, day);
    if b.len() > split && !b[split].is_ascii() {
        return Err("a date separator outside ASCII");
    }
    let mut clock = [0; 4];
    let mut offset = 0;
    if b.len() > split {
        let from = split + 1;
        let zone = (from..b.len()).find(|&i| matches!(b[i], b'+' | b'-' | b'Z'));
        let Some((parsed, more)) = iso_clock(b, from, zone.unwrap_or(b.len())) else {
            return Ok(None);
        };
        clock = parsed;
        match zone {
            None if more => return Ok(None),
            Some(z) if b[z] == b'Z' => {
                if z + 1 < b.len() {
                    return Ok(None);
                }
            }
            Some(z) => {
                let Some((tz, false)) = iso_clock(b, z + 1, b.len()) else {
                    return Ok(None);
                };
                offset = (tz[0] * 3600 + tz[1] * 60 + tz[2]) * 1_000_000 + tz[3];
                if offset >= DAY_US {
                    return Ok(None);
                }
                if b[z] == b'-' {
                    offset = -offset;
                }
            }
            None => {}
        }
    }
    if clock[0] > 23 || clock[1] > 59 || clock[2] > 59 {
        return Ok(None);
    }
    let local = days * DAY_US + (clock[0] * 3600 + clock[1] * 60 + clock[2]) * 1_000_000 + clock[3];
    let utc = local - offset;
    let min = days_from_civil(1, 1, 1) * DAY_US;
    let max = days_from_civil(10_000, 1, 1) * DAY_US;
    Ok((min..max).contains(&utc).then_some(utc))
}

/// `chunking.markdown._parse_validity_bound`.
pub fn validity_bound(value: &str, upper: bool) -> Option<i64> {
    let c: Vec<char> = value.strip_suffix('\n').unwrap_or(value).chars().collect();
    let num = |a: usize, b: usize| {
        c.get(a..b)?
            .iter()
            .try_fold(0i64, |n, d| Some(n * 10 + i64::from(decimal(*d)?)))
    };
    let year = num(0, 4)?;
    if c.get(4) != Some(&'-') || !(1..=9999).contains(&year) {
        return None;
    }
    let (start, end) = if c.len() == 10 && c[7] == '-' {
        let (month, day) = (num(5, 7)? as u32, num(8, 10)? as u32);
        if !(1..=12).contains(&month) || day < 1 || day > days_in_month(year, month) {
            return None;
        }
        let start = days_from_civil(year, month, day);
        (start, start + 1)
    } else if c.len() == 7 && c[5] == 'Q' && ('1'..='4').contains(&c[6]) {
        let first = (c[6] as u32 - '1' as u32) * 3 + 1;
        let next = if first == 10 {
            (year + 1, 1)
        } else {
            (year, first + 3)
        };
        (
            days_from_civil(year, first, 1),
            days_from_civil(next.0, next.1, 1),
        )
    } else {
        return None;
    };
    Some(if upper {
        end * 86_400 - 1
    } else {
        start * 86_400
    })
}

/// Whether Python raises on this upper bound: the day after it is past `datetime.max`.
pub fn validity_upper_overflows(value: &str) -> bool {
    validity_bound(value, true) >= Some(days_from_civil(10_000, 1, 1) * 86_400 - 1)
}
