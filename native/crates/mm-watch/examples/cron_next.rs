//! Reads `<microseconds since the epoch> <cron expression>` lines and prints the next slot of
//! each, `none`, or `refused`, for tests/parity-watch/cron.py.

use mm_watch::cron::Cron;
use std::io::BufRead;

fn main() {
    for line in std::io::stdin().lock().lines().map_while(Result::ok) {
        let (base, text) = line.split_once(' ').unwrap_or_default();
        println!(
            "{}",
            match (Cron::parse(text), base.parse()) {
                (Some(cron), Ok(base)) => cron
                    .next(base)
                    .map_or("none".into(), |slot| slot.to_string()),
                _ => "refused".into(),
            }
        );
    }
}
