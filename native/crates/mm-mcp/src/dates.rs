//! `datetime.fromisoformat` / `isoformat` and `_parse_recall_date` (server/helpers.py).

use crate::text::{decimal, str_repr};
use mm_core::py;

/// A `datetime`; `offset` is the UTC offset in microseconds, `None` when naive.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DateTime {
    /// Days since 0001-01-01.
    day: i64,
    micro: i64,
    offset: Option<i64>,
}

const DAY: i64 = 86_400_000_000;
const MAX_DAY: i64 = 3_652_058;

fn leap(year: i64) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

fn month_days(year: i64, month: i64) -> i64 {
    match month {
        2 => 28 + i64::from(leap(year)),
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

fn days_before_year(year: i64) -> i64 {
    let y = year - 1;
    y * 365 + y / 4 - y / 100 + y / 400
}

fn day_number(year: i64, month: i64, day: i64) -> Option<i64> {
    if !(1..=9999).contains(&year) || !(1..=12).contains(&month) {
        return None;
    }
    if !(1..=month_days(year, month)).contains(&day) {
        return None;
    }
    let months: i64 = (1..month).map(|m| month_days(year, m)).sum();
    Some(days_before_year(year) + months + day - 1)
}

/// The first day of ISO week 1 of `year`.
fn week_one(year: i64) -> i64 {
    let first = days_before_year(year);
    let weekday = first % 7;
    let monday = first - weekday;
    if weekday > 3 { monday + 7 } else { monday }
}

fn iso_week_day(year: i64, week: i64, day: i64) -> Option<i64> {
    if !(1..=9999).contains(&year) || !(1..=7).contains(&day) {
        return None;
    }
    if !(1..=52).contains(&week) {
        let first = days_before_year(year) % 7;
        let long = first == 3 || (first == 2 && leap(year));
        if week != 53 || !long {
            return None;
        }
    }
    let found = week_one(year) + (week - 1) * 7 + day - 1;
    (0..=MAX_DAY).contains(&found).then_some(found)
}

fn digits(text: &[u8], at: &mut usize, count: usize) -> Option<i64> {
    let mut value = 0;
    for _ in 0..count {
        let d = text.get(*at)?.checked_sub(b'0').filter(|d| *d < 10)?;
        value = value * 10 + i64::from(d);
        *at += 1;
    }
    Some(value)
}

fn parse_date(text: &[u8]) -> Option<i64> {
    let mut at = 0;
    let year = digits(text, &mut at, 4)?;
    let separated = text.get(at) == Some(&b'-');
    at += usize::from(separated);
    let dash = |at: &mut usize| {
        if separated {
            *at += 1;
            return text.get(*at - 1) == Some(&b'-');
        }
        true
    };
    if text.get(at) == Some(&b'W') {
        at += 1;
        let week = digits(text, &mut at, 2)?;
        let mut day = 1;
        if at < text.len() {
            if !dash(&mut at) {
                return None;
            }
            day = digits(text, &mut at, 1)?;
        }
        // CPython reads no further here: `date.fromisoformat("2024W40522")` is a date.
        return iso_week_day(year, week, day);
    }
    let month = digits(text, &mut at, 2)?;
    if !dash(&mut at) {
        return None;
    }
    let day = digits(text, &mut at, 2)?;
    (at == text.len()).then(|| day_number(year, month, day))?
}

/// Whether `date.fromisoformat(text)` succeeds.
fn is_date(text: &str) -> bool {
    matches!(text.len(), 7 | 8 | 10) && parse_date(text.as_bytes()).is_some()
}

/// Where the date part ends, in bytes; the shapes are told apart by their fifth and sixth
/// characters.
fn date_end(t: &[u8]) -> Option<usize> {
    let digit = |i: usize| t.get(i).is_some_and(u8::is_ascii_digit);
    if t.len() == 7 {
        return Some(7);
    }
    if t[4] == b'-' {
        if t[5] != b'W' {
            return Some(10);
        }
        if t.len() > 8 && t[8] == b'-' {
            return match t.len() {
                9 => None,
                n if n > 10 && digit(10) => Some(8),
                _ => Some(10),
            };
        }
        return Some(8);
    }
    if t[4] == b'W' {
        let end = (7..t.len()).find(|&i| !digit(i)).unwrap_or(t.len());
        return Some(if end < 9 {
            end
        } else if end % 2 == 0 {
            7
        } else {
            8
        });
    }
    Some(8)
}

/// Hours, minutes, seconds and microseconds, and whether the text ended there. CPython looks at
/// the second answer only where no offset follows, so `12:30x+00:00` is half past twelve.
fn parse_clock(t: &[u8]) -> Option<([i64; 4], bool)> {
    let mut out = [0; 4];
    let mut at = 0;
    let mut separated = true;
    for i in 0..3 {
        out[i] = digits(t, &mut at, 2)?;
        let Some(&c) = t.get(at) else {
            return Some((out, true));
        };
        if i == 0 {
            separated = c == b':';
        }
        at += 1;
        if at >= t.len() {
            return Some((out, false));
        }
        if separated && c == b':' {
            // After the seconds a colon introduces the fraction as well as a point does.
        } else if c == b'.' || c == b',' {
            break;
        } else if !separated {
            // After compact seconds the next digits are the fraction, with or without a point.
            at -= 1;
        } else {
            return None;
        }
    }
    let count = (t.len() - at).min(6);
    out[3] = digits(t, &mut at, count)? * 10_i64.pow(6 - count as u32);
    Some((out, t[at..].iter().all(u8::is_ascii_digit)))
}

fn micros([h, m, s, us]: [i64; 4]) -> i64 {
    ((h * 60 + m) * 60 + s) * 1_000_000 + us
}

impl DateTime {
    /// `datetime.fromisoformat(text)`.
    pub fn parse(text: &str) -> Option<DateTime> {
        let t = text.as_bytes();
        if t.len() < 7 {
            return None;
        }
        let end = date_end(t)?;
        let day = parse_date(t.get(..end)?)?;
        let rest = text.get(end..)?;
        let mut chars = rest.chars();
        if chars.next().is_none() {
            return Some(DateTime {
                day,
                micro: 0,
                offset: None,
            });
        }
        let clock = chars.as_str().as_bytes();
        if clock.is_empty() {
            return None;
        }
        let zone = clock
            .iter()
            .position(|c| matches!(c, b'+' | b'-' | b'Z'))
            .unwrap_or(clock.len());
        let (time, ended) = parse_clock(&clock[..zone])?;
        if !ended && zone == clock.len() {
            return None;
        }
        let offset = match clock.get(zone) {
            None => None,
            Some(b'Z') => (zone + 1 == clock.len()).then_some(Some(0))?,
            Some(sign) => {
                // Only the whole offset has a limit: `+05:30:71` is one second past `+05:31:10`.
                let (parts, ended) = parse_clock(&clock[zone + 1..])?;
                let size = micros(parts);
                if !ended || size >= DAY {
                    return None;
                }
                // An offset under one second is no offset.
                let size = if size < 1_000_000 { 0 } else { size };
                Some(if *sign == b'-' { -size } else { size })
            }
        };
        if time[0] > 23 || time[1] > 59 || time[2] > 59 {
            return None;
        }
        Some(DateTime {
            day,
            micro: micros(time),
            offset,
        })
    }

    fn utc(year: i64, month: i64, day: i64) -> Option<DateTime> {
        Some(DateTime {
            day: day_number(year, month, day)?,
            micro: 0,
            offset: Some(0),
        })
    }

    /// A naive value read as UTC, an aware one converted; `None` past the representable years.
    fn to_utc(self) -> Option<DateTime> {
        let total = self.day * DAY + self.micro - self.offset.unwrap_or(0);
        let day = total.div_euclid(DAY);
        (0..=MAX_DAY).contains(&day).then_some(DateTime {
            day,
            micro: total.rem_euclid(DAY),
            offset: Some(0),
        })
    }

    fn next_day(self) -> Option<DateTime> {
        (self.day < MAX_DAY).then_some(DateTime {
            day: self.day + 1,
            ..self
        })
    }

    pub fn ymd(&self) -> (i64, i64, i64) {
        let mut year = self.day / 366 + 1;
        while year < 9999 && days_before_year(year + 1) <= self.day {
            year += 1;
        }
        let mut rest = self.day - days_before_year(year);
        let mut month = 1;
        while rest >= month_days(year, month) {
            rest -= month_days(year, month);
            month += 1;
        }
        (year, month, rest + 1)
    }

    /// `strftime("%Y-%m-%d")` for the years a store can hold.
    pub fn date(&self) -> String {
        let (y, m, d) = self.ymd();
        format!("{y:04}-{m:02}-{d:02}")
    }

    /// `(self - earlier).days`.
    pub fn days_since(&self, earlier: &DateTime) -> i64 {
        (self.instant() - earlier.instant()).div_euclid(DAY)
    }

    /// The same time of day, no earlier than the first day there is.
    pub fn minus_days(&self, days: i64) -> DateTime {
        DateTime {
            day: (self.day - days).max(0),
            ..*self
        }
    }

    /// The year and the week of `isocalendar()`.
    pub fn iso_week(&self) -> (i64, i64) {
        // The Thursday of a week lies in the year the week belongs to; day 0 is a Monday.
        let thursday = self.day.div_euclid(7) * 7 + 3;
        let year = DateTime {
            day: thursday,
            ..*self
        }
        .ymd()
        .0;
        (year, (thursday - days_before_year(year)) / 7 + 1)
    }

    fn instant(&self) -> i64 {
        self.day * DAY + self.micro - self.offset.unwrap_or(0)
    }

    /// `isoformat()`.
    pub fn isoformat(&self) -> String {
        let clock = |micro: i64| {
            let s = micro / 1_000_000;
            (s / 3600, s / 60 % 60, s % 60, micro % 1_000_000)
        };
        let (h, m, s, us) = clock(self.micro);
        let mut out = format!("{}T{h:02}:{m:02}:{s:02}", self.date());
        if us != 0 {
            out += &format!(".{us:06}");
        }
        if let Some(offset) = self.offset {
            let (h, m, s, us) = clock(offset.abs());
            out += &format!("{}{h:02}:{m:02}", if offset < 0 { '-' } else { '+' });
            if s != 0 || us != 0 {
                out += &format!(":{s:02}");
            }
            if us != 0 {
                out += &format!(".{us:06}");
            }
        }
        out
    }

    /// `datetime.now(UTC)`.
    pub fn now() -> DateTime {
        let since = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |d| d.as_micros() as i64);
        DateTime {
            day: 719_162 + since / DAY,
            micro: since % DAY,
            offset: Some(0),
        }
    }
}

impl PartialOrd for DateTime {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        self.instant().partial_cmp(&other.instant())
    }
}

/// `\d{min,max}` over the whole of `text`.
fn number(text: &str, min: usize, max: usize) -> Option<i64> {
    let mut value = 0;
    let mut count = 0;
    for c in text.chars() {
        value = value * 10 + i64::from(decimal(c)?);
        count += 1;
        if count > max {
            return None;
        }
    }
    (count >= min).then_some(value)
}

/// `YYYY-MM-DD`.
fn is_calendar_date(parts: &[&str]) -> bool {
    matches!(parts, [y, m, d]
        if number(y, 4, 4).is_some() && number(m, 2, 2).is_some() && number(d, 2, 2).is_some())
}

/// `_names_a_whole_day`: a year, a month or a day, and no time.
pub fn names_a_whole_day(raw: &str) -> bool {
    let parts: Vec<&str> = py::strip(raw).split('-').collect();
    match parts[..] {
        [y] => number(y, 1, 4).is_some(),
        [y, m] => number(y, 1, 4).is_some() && number(m, 1, 2).is_some(),
        _ => is_calendar_date(&parts),
    }
}

fn recall_bound(s: &str, end_of_period: bool) -> Option<DateTime> {
    if let Some(year) = number(s, 1, 4) {
        return DateTime::utc(year + i64::from(end_of_period), 1, 1);
    }
    let parts: Vec<&str> = s.split('-').collect();
    if let [y, m] = parts[..]
        && let (Some(year), Some(month)) = (number(y, 1, 4), number(m, 1, 2))
    {
        return match (end_of_period, month) {
            (true, 12) => DateTime::utc(year + 1, 1, 1),
            (true, _) => DateTime::utc(year, month + 1, 1),
            (false, _) => DateTime::utc(year, month, 1),
        };
    }
    let calendar = is_calendar_date(&parts);
    if !calendar && is_date(s) {
        return None;
    }
    let bound = DateTime::parse(s)?.to_utc()?;
    if end_of_period && calendar {
        bound.next_day()
    } else {
        Some(bound)
    }
}

/// The time that many minutes from now, as `isoformat(timespec="seconds")`; `None` past year 9999.
pub fn minutes_from_now(minutes: i64) -> Option<String> {
    const LAST: i64 = 253_402_300_799;
    let at = mm_core::isotime::now_unix().checked_add(minutes.checked_mul(60)?)?;
    (at <= LAST).then(|| mm_core::isotime::utc_isoformat_seconds(at))
}

/// `_parse_recall_date`: the bound in UTC, or the text of its `ValueError`.
pub fn parse_recall_date(raw: &str, end_of_period: bool) -> Result<DateTime, String> {
    let s = py::strip(raw);
    recall_bound(s, end_of_period).ok_or_else(|| {
        format!(
            "Invalid date: {}. Use YYYY, YYYY-MM, YYYY-MM-DD or ISO datetime.",
            str_repr(s)
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bound(s: &str, end: bool) -> String {
        parse_recall_date(s, end).map_or_else(|e| e, |d| d.isoformat())
    }

    #[test]
    fn periods() {
        assert_eq!(bound("2026", true), "2027-01-01T00:00:00+00:00");
        assert_eq!(bound("2026-12", true), "2027-01-01T00:00:00+00:00");
        assert_eq!(bound("2026-02-28", true), "2026-03-01T00:00:00+00:00");
        assert_eq!(
            bound("2026-01-01T00:00:00+09:00", false),
            "2025-12-31T15:00:00+00:00"
        );
        assert!(bound("9999-12-31T23:30:00-01:00", false).starts_with("Invalid date"));
        assert!(bound("20260406", false).starts_with("Invalid date: '20260406'."));
        assert!(bound("2026-W15", false).starts_with("Invalid date"));
    }

    #[test]
    fn weeks_belong_to_the_year_of_their_thursday() {
        for (day, week) in [
            ("2024-12-30", (2025, 1)),
            ("2027-01-03", (2026, 53)),
            ("2021-01-03", (2020, 53)),
            ("2026-12-27", (2026, 52)),
            ("0001-01-01", (1, 1)),
        ] {
            assert_eq!(DateTime::parse(day).unwrap().iso_week(), week, "{day}");
        }
    }

    #[test]
    fn round_trip() {
        for s in [
            "2026-12-27T00:41:31.000120+00:00",
            "2024-02-29T23:59:59",
            "0001-01-01T00:00:00-05:30",
        ] {
            assert_eq!(DateTime::parse(s).unwrap().isoformat(), s);
        }
    }
}
