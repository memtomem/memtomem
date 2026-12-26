//! The next slot of a cron expression in UTC, as croniter 8 finds it.
//!
//! Five fields of numbers, names, ranges, steps and lists. What croniter has beyond them
//! (`?`, `#`, `l`, `w`, random and hashed fields, seconds, years, ranges that wrap or have one value) is refused.

use mm_core::isotime::{civil_from_days, days_from_civil};

const MINUTE: i64 = 60_000_000;
const DAY_MINUTES: i64 = 24 * 60;
/// croniter gives up on an expression that has no slot for this long.
const HORIZON_DAYS: i64 = 50 * 366;

const MONTHS: [&str; 12] = [
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
];
const DAYS: [&str; 7] = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"];

/// The values a field allows, as bits, and whether it is a bare `*`.
#[derive(Clone, Copy)]
struct Field {
    bits: u64,
    any: bool,
}

impl Field {
    fn has(self, n: i64) -> bool {
        self.bits >> n & 1 == 1
    }
}

fn field(text: &str, low: u32, high: u32, names: &[&str], first: u32) -> Option<Field> {
    let value = |t: &str| -> Option<u32> {
        if let Some(i) = names.iter().position(|n| *n == t) {
            return Some(i as u32 + first);
        }
        let digits = (1..=2).contains(&t.len()) && t.bytes().all(|b| b.is_ascii_digit());
        digits.then(|| t.parse().ok()).flatten()
    };
    let mut bits = 0u64;
    for part in text.split(',') {
        let (range, step) = match part.split_once('/') {
            Some((range, step)) => (range, value(step).filter(|_| step.len() < 3)?),
            None => (part, 1),
        };
        if step == 0 || names.contains(&part.split('/').nth(1).unwrap_or_default()) {
            return None;
        }
        let (from, to) = match range.split_once('-') {
            Some((a, b)) => (value(a)?, value(b)?),
            None if range == "*" && (part != "*" || text == "*") => (low, high),
            None if part.contains('/') => (value(range)?, high),
            None => (value(range)?, value(range)?),
        };
        // croniter reads a range that ends where it starts as one around the whole field.
        if from < low || to > high || from > to || (range.contains('-') && from == to) {
            return None;
        }
        for n in (from..=to).step_by(step as usize) {
            bits |= 1 << n;
        }
    }
    Some(Field {
        bits,
        any: text == "*",
    })
}

pub struct Cron {
    minute: Field,
    hour: Field,
    day: Field,
    month: Field,
    weekday: Field,
}

impl Cron {
    /// `None` for an expression this does not cover, valid for croniter or not.
    pub fn parse(text: &str) -> Option<Self> {
        let text = text.to_ascii_lowercase();
        let fields: Vec<&str> = text.split_ascii_whitespace().collect();
        let [minute, hour, day, month, weekday] = fields.as_slice() else {
            return None;
        };
        // 7 is Sunday too, but where a step or range reaches it croniter has rules of its own.
        if weekday.contains('7') && weekday.contains(['/', '-']) {
            return None;
        }
        let mut weekday = if weekday.contains('7') {
            field(weekday, 0, 7, &DAYS, 0)?
        } else {
            field(weekday, 0, 6, &DAYS, 0)?
        };
        if weekday.has(7) {
            weekday.bits |= 1;
        }
        Some(Self {
            minute: field(minute, 0, 59, &[], 0)?,
            hour: field(hour, 0, 23, &[], 0)?,
            day: field(day, 1, 31, &[], 0)?,
            month: field(month, 1, 12, &MONTHS, 1)?,
            weekday,
        })
    }

    fn day_matches(&self, days: i64) -> bool {
        let (_, month, day) = civil_from_days(days);
        if !self.month.has(month) {
            return false;
        }
        // 1970-01-01 was a Thursday.
        let weekday = (days + 4).rem_euclid(7);
        let (by_day, by_weekday) = (self.day.has(day), self.weekday.has(weekday));
        // Two restricted day fields are alternatives.
        if !self.day.any && !self.weekday.any {
            by_day || by_weekday
        } else {
            by_day && by_weekday
        }
    }

    /// The first slot after `after`, both in microseconds since the epoch.
    pub fn next(&self, after: i64) -> Option<i64> {
        let first = after.div_euclid(MINUTE) + 1;
        let start = first.div_euclid(DAY_MINUTES);
        let (year, month, _) = civil_from_days(start);
        let end = days_from_civil(year, month, 1) + HORIZON_DAYS;
        for day in start..end {
            if !self.day_matches(day) {
                continue;
            }
            let from = if day == start {
                first.rem_euclid(DAY_MINUTES)
            } else {
                0
            };
            let slot = (from..DAY_MINUTES)
                .find(|m| self.hour.has(m / 60) && self.minute.has(m % 60))
                .map(|m| (day * DAY_MINUTES + m) * MINUTE);
            if slot.is_some() {
                return slot;
            }
        }
        None
    }
}
