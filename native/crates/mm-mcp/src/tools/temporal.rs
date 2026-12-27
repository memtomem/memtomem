//! How a topic went over time, and how many memories came on each day (temporal.py).

use super::Context;
use super::session::storage;
use crate::args::Args;
use crate::backend::{Answer, TopicRequest};
use crate::dates::{DateTime, names_a_whole_day, parse_recall_date};
use crate::text::str_repr;
use mm_core::labels::{Labels, only_python};
use mm_core::model::SearchResult;
use mm_core::py;
use std::collections::BTreeMap;

const MOST: i64 = 500;

/// `mem_timeline`.
pub fn timeline(args: &Args, cx: &Context) -> Answer<String> {
    let topic = args.string("topic");
    let limit = match super::within(args.int("limit"), 1, MOST) {
        Ok(limit) => limit,
        Err(shown) => {
            return Ok(format!(
                "Error: limit must be between 1 and {MOST}, got {shown}."
            ));
        }
    };
    let scope = args.optional("scope");
    if let Err(crate::backend::Failure::Known(why)) = cx.backend.check_scope(scope.as_deref()) {
        return Ok(format!("Error: {why}"));
    }
    let bound = |name, end| {
        let given = args.optional(name).filter(|text| !text.is_empty());
        given.map(|text| parse_recall_date(&text, end)).transpose()
    };
    let (since, until) = match (bound("since", false), bound("until", true)) {
        (Ok(since), Ok(until)) => (since, until),
        (Err(why), _) | (_, Err(why)) => return Ok(format!("Error: {why}")),
    };
    if let (Some(since), Some(until)) = (since, until)
        && since >= until
    {
        return Ok("Error: 'since' must be earlier than 'until'.".into());
    }
    let none = || Ok(format!("No memories found for topic '{topic}'."));
    if py::strip(&topic).is_empty() {
        return none();
    }
    (cx.open)()?;
    let mut found = cx.backend.topic(&TopicRequest {
        topic: topic.clone(),
        top_k: limit + 1,
        namespace: args.optional("namespace"),
        scope,
        since: since.map(|at| at.isoformat()),
        until: until.map(|at| at.isoformat()),
    })?;
    // One more than asked for tells that there are more.
    let keep = usize::try_from(limit).unwrap_or(0);
    let more = found.len() > keep;
    found.truncate(keep);
    let mut out = match periods(&found) {
        periods if periods.is_empty() => return none(),
        periods => shown(&topic, &periods)?,
    };
    if more {
        let advice = if limit < MOST {
            format!("Raise limit (max {MOST}) to see more.")
        } else {
            "Try a narrower topic or since/until; the timeline may still be incomplete.".into()
        };
        out +=
            &format!("\n\nMore memories in this period match; showing the top {limit}. {advice}");
    }
    Ok(out)
}

type Dated<'a> = (DateTime, &'a SearchResult);

/// `build_timeline`: the memories of each month, or of each ISO week of a span up to 90 days.
fn periods(found: &[SearchResult]) -> BTreeMap<String, Vec<Dated<'_>>> {
    let mut dated: Vec<Dated> = found
        .iter()
        .filter_map(|result| Some((DateTime::parse(&result.chunk.created_at)?, result)))
        .collect();
    dated.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
    let mut periods: BTreeMap<String, Vec<Dated>> = BTreeMap::new();
    let (Some(first), Some(last)) = (dated.first(), dated.last()) else {
        return periods;
    };
    let monthly = last.0.days_since(&first.0) > 90;
    for (at, result) in dated {
        let label = if monthly {
            at.date()[..7].to_owned()
        } else {
            let (year, week) = at.iso_week();
            format!("{year}-W{week:02}")
        };
        periods.entry(label).or_default().push((at, result));
    }
    periods
}

/// `format_source_name`.
fn file_name(source: &str) -> &str {
    let mut parts = source.split(['/', '\\']).filter(|part| !part.is_empty());
    parts.next_back().unwrap_or(source)
}

/// `format_timeline`.
fn shown(topic: &str, periods: &BTreeMap<String, Vec<Dated>>) -> Answer<String> {
    let edge = |items: Option<&Vec<Dated>>, last: bool| {
        let item = items.and_then(|items| if last { items.last() } else { items.first() });
        item.map_or_else(String::new, |(at, _)| at.date())
    };
    let mut lines = vec![
        format!(
            "Timeline for \"{topic}\" ({} -> {}):",
            edge(periods.values().next(), false),
            edge(periods.values().next_back(), true)
        ),
        String::new(),
    ];
    let mut total = 0;
    for (label, items) in periods {
        let mut sources: Vec<&str> = Vec::new();
        let mut topics: Vec<&str> = Vec::new();
        for (_, result) in items {
            let meta = &result.chunk.metadata;
            if !sources.contains(&meta.source_file.as_str()) {
                sources.push(&meta.source_file);
            }
            // How Python tells values apart as dict keys, and then joins them, is left to it.
            let Labels::Texts(tags) = &meta.tags else {
                return Err(only_python("values that are not text").into());
            };
            for tag in tags {
                if !topics.contains(&tag.as_str()) {
                    topics.push(tag);
                }
            }
        }
        lines.push(format!("## {label} ({} memories)", items.len()));
        // Python takes three out of a set, in an order of its process.
        let sources: Vec<&str> = sources.into_iter().take(3).map(file_name).collect();
        let sources = sources.join(", ");
        if !sources.is_empty() {
            lines.push(format!("Sources: {sources}"));
        }
        topics.truncate(5);
        if !topics.is_empty() {
            lines.push(format!("Topics: {}", topics.join(", ")));
        }
        let sample: String = items[0].1.chunk.content.chars().take(200).collect();
        let sample = sample.replace('\n', " ");
        lines.push(format!(
            "  - [{}] {}...",
            items[0].0.date(),
            py::strip(&sample)
        ));
        lines.push(String::new());
        total += items.len();
    }
    lines.push(format!(
        "Total: {total} memories across {} periods",
        periods.len()
    ));
    Ok(lines.join("\n"))
}

/// `mem_activity`.
pub fn activity(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let given = |name| args.optional(name).filter(|text| !text.is_empty());
    let (since, until) = (given("since"), given("until"));
    for (name, value) in [("since", &since), ("until", &until)] {
        if let Some(value) = value.as_ref().filter(|value| !names_a_whole_day(value)) {
            return Ok(format!(
                "Error: {name}={} names a time of day, but this summary counts whole days. Use \
                 YYYY, YYYY-MM, or YYYY-MM-DD.",
                str_repr(value)
            ));
        }
    }
    let now = DateTime::now();
    let from = match since.map(|text| parse_recall_date(&text, false)) {
        None => now.minus_days(30),
        Some(Ok(from)) => from,
        Some(Err(why)) => return Ok(format!("Error: {why}")),
    };
    // The bound of a period is the start of the next one, and the last day counts.
    let (to, last) = match until.map(|text| parse_recall_date(&text, true)) {
        None => (now, now.date()),
        Some(Ok(to)) => (to, to.minus_days(1).date()),
        Some(Err(why)) => return Ok(format!("Error: {why}")),
    };
    if from >= to {
        return Ok("Error: 'since' must be earlier than 'until'.".into());
    }
    let first = from.date();
    let namespace = given("namespace");
    let days = cx
        .backend
        .store()?
        .activity(&first, &last, namespace.as_deref())
        .map_err(|error| storage(error.into()))?;
    if days.is_empty() {
        return Ok(format!("No activity found between {first} and {last}."));
    }
    let mut lines = vec![
        format!("Memory Activity ({first} -> {last}):"),
        String::new(),
        "Date       | Created | Updated | Accessed".into(),
        "-----------|---------|---------|--------".into(),
    ];
    let mut totals = [0; 3];
    for (day, counts) in &days {
        let [created, updated, accessed] = counts;
        lines.push(format!(
            "{day} | {created:>7} | {updated:>7} | {accessed:>7}"
        ));
        for (total, count) in totals.iter_mut().zip(counts) {
            *total += count;
        }
    }
    let [created, updated, accessed] = totals;
    lines.push(String::new());
    lines.push(format!(
        "Totals: {created} created, {updated} updated, {accessed} accessed"
    ));
    lines.push(
        "Created and updated count stored chunk rows, held and pending sources included; \
         accessed counts recorded accesses, in every namespace."
            .into(),
    );
    Ok(lines.join("\n"))
}
