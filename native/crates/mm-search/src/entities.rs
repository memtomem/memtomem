//! Query entities for the entity-match boost: `extract_query_entities` over the regex extractor of
//! `memtomem.tools.entity_extraction`.

use std::sync::LazyLock;

use fancy_regex::Regex;
use mm_core::py;

const MAX_QUERY_ENTITIES: usize = 8;

const MONTHS: [&str; 23] = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
];

/// Sorted, as the alternation is built.
#[rustfmt::skip]
const KNOWN_TECH: [&str; 61] = [
    "angular", "anthropic", "aws", "azure", "circleci", "django", "docker", "elasticsearch",
    "embeddings", "express", "fastapi", "flask", "gcp", "git", "github", "gitlab", "golang",
    "graphql", "grpc", "heroku", "java", "javascript", "jenkins", "k8s", "kafka", "kotlin",
    "kubernetes", "langchain", "langgraph", "linux", "llm", "mcp", "mongodb", "mysql", "netlify",
    "nextjs", "nginx", "ollama", "openai", "postgresql", "prisma", "python", "pytorch", "rabbitmq",
    "rag", "react", "redis", "rest", "ruby", "rust", "sqlite", "supabase", "swift", "tailwind",
    "tensorflow", "terraform", "typescript", "vercel", "vite", "vue", "webpack",
];

/// `\s` and `\d` of Python's `re`. The age keeps a class to the reference's Unicode version.
const S: &str = r"[\s\x1c-\x1f]";
const D: &str = r"[\p{Nd}&&\p{age:15.1}]";
/// A word character outside Hangul, kana and Han, which attach to a Latin word without a space.
const B: &str = r"[[[\p{L}\p{N}_]&&\p{age:15.1}]--[\u{1100}-\u{11ff}\u{3040}-\u{30ff}\u{3130}-\u{318f}\u{31f0}-\u{31ff}\u{3400}-\u{4dbf}\u{4e00}-\u{9fff}\u{ac00}-\u{d7af}\u{f900}-\u{faff}\u{ff66}-\u{ff9f}]]";

/// `word` as `re.IGNORECASE` matches it, which pairs four letters outside ASCII with i, k and s.
fn any_case(word: &str) -> String {
    let mut out = String::new();
    for c in word.chars() {
        match c.to_ascii_lowercase() {
            ' ' => {
                out.push_str(S);
                out.push('+');
            }
            'i' => out.push_str("[iI\u{130}\u{131}]"),
            'k' => out.push_str("[kK\u{212a}]"),
            's' => out.push_str("[sS\u{17f}]"),
            l if l.is_ascii_lowercase() => {
                out.push('[');
                out.push(l);
                out.push(l.to_ascii_uppercase());
                out.push(']');
            }
            other => out.push(other),
        }
    }
    out
}

fn alternation(words: &[&str]) -> String {
    words
        .iter()
        .map(|w| any_case(w))
        .collect::<Vec<_>>()
        .join("|")
}

fn regex(pattern: &str) -> Option<Regex> {
    Regex::new(pattern).ok()
}

static PERSON: LazyLock<Option<Regex>> = LazyLock::new(|| {
    regex(&format!(
        "(?:(?:by|from|cc|to|with|author|assigned|reviewer){S}*[:\\s\\x1c-\\x1f]+)\
         ([A-Z][a-z]+(?:{S}+[A-Z][a-z]+){{1,3}})"
    ))
});
static MENTION: LazyLock<Option<Regex>> = LazyLock::new(|| regex(&format!("@([a-zA-Z]{B}{{2,}})")));
static ISO_DATE: LazyLock<Option<Regex>> =
    LazyLock::new(|| regex(&format!("(?<!{B})({D}{{4}}-{D}{{2}}-{D}{{2}})(?!{B})")));
static NATURAL_DATE: LazyLock<Option<Regex>> = LazyLock::new(|| {
    regex(&format!(
        "(?<!{B})((?:{}){S}+{D}{{1,2}}(?:{})?(?:,?{S}+{D}{{4}})?)(?!{B})",
        alternation(&MONTHS),
        alternation(&["st", "nd", "rd", "th"])
    ))
});
static DECISION: LazyLock<Option<Regex>> = LazyLock::new(|| {
    regex(&format!(
        "(?m)^[\\s\\x1c-\\x1f*-]*(?:{})[:\\s\\x1c-\\x1f]+(.+)$",
        alternation(&[
            "Decision",
            "Decided",
            "We will",
            "Agreed",
            "Resolved",
            "Conclusion"
        ])
    ))
});
static ACTION: LazyLock<Option<Regex>> = LazyLock::new(|| {
    regex(&format!(
        "(?m)(?:^|\\n){S}*(?:(?:{})[:\\s\\x1c-\\x1f]+(.+)|-{S}*\\[{S}*\\]{S}+(.+)|\
         (?:{})[:\\s\\x1c-\\x1f]+(.+))",
        alternation(&["TODO", "FIXME", "HACK", "XXX", "ACTION"]),
        alternation(&["Action item"])
    ))
});
static TECH: LazyLock<Option<Regex>> =
    LazyLock::new(|| regex(&format!("(?<!{B})({})(?!{B})", alternation(&KNOWN_TECH))));
static PASCAL: LazyLock<Option<Regex>> =
    LazyLock::new(|| regex(&format!("(?<!{B})([A-Z][a-z]+(?:[A-Z][a-z]+)+)(?!{B})")));
static QUOTED: LazyLock<Option<Regex>> = LazyLock::new(|| regex("\"([^\"]{3,50})\""));

struct Entity {
    kind: &'static str,
    value: String,
    at: usize,
}

/// Every match: its start, and its first group that took part with that group's start.
fn matches<'t>(re: &Option<Regex>, text: &'t str) -> Vec<(usize, &'t str, usize)> {
    let Some(re) = re else {
        return Vec::new();
    };
    re.captures_iter(text)
        .map_while(Result::ok)
        .filter_map(|found| {
            let whole = found.get(0)?;
            let group = (1..found.len()).find_map(|i| found.get(i))?;
            Some((whole.start(), group.as_str(), group.start()))
        })
        .collect()
}

fn chars(s: &str) -> usize {
    s.chars().count()
}

/// `extract_entities` for the kinds asked for, first of each folded value.
fn extract(text: &str, kinds: &[String]) -> Vec<Entity> {
    let wanted = |kind: &str| kinds.iter().any(|k| k == kind);
    let mut out: Vec<Entity> = Vec::new();
    let mut push = |kind, value: &str, at| {
        out.push(Entity {
            kind,
            value: value.to_owned(),
            at,
        })
    };
    if wanted("person") {
        for (_, name, at) in matches(&PERSON, text) {
            let name = py::strip(name);
            if chars(name) > 3 {
                push("person", name, at);
            }
        }
        for (at, name, _) in matches(&MENTION, text) {
            push("person", &format!("@{name}"), at);
        }
    }
    if wanted("date") {
        for (at, date, _) in matches(&ISO_DATE, text) {
            push("date", date, at);
        }
        for (at, date, _) in matches(&NATURAL_DATE, text) {
            push("date", py::strip(date), at);
        }
    }
    if wanted("decision") {
        for (at, value, _) in matches(&DECISION, text) {
            let value = py::strip(value);
            if chars(value) > 5 {
                push("decision", py::head(value, 200), at);
            }
        }
    }
    if wanted("action_item") {
        for (at, value, _) in matches(&ACTION, text) {
            let value = py::strip(value);
            if chars(value) > 3 {
                push("action_item", py::head(value, 200), at);
            }
        }
    }
    if wanted("technology") {
        let mut seen: Vec<String> = Vec::new();
        for (_, word, at) in matches(&TECH, text) {
            let tech = py::lower(word);
            if !seen.contains(&tech) && KNOWN_TECH.contains(&tech.as_str()) {
                seen.push(tech);
                push("technology", word, at);
            }
        }
        for (at, word, _) in matches(&PASCAL, text) {
            if chars(word) > 4 && !KNOWN_TECH.contains(&py::lower(word).as_str()) {
                push("technology", word, at);
            }
        }
    }
    if wanted("concept") {
        for (at, term, _) in matches(&QUOTED, text) {
            let term = py::strip(term);
            if chars(term) > 3 {
                push("concept", term, at);
            }
        }
    }
    out
}

/// `extract_query_entities`: up to eight `(type, folded value)` keys, in text order. A technology
/// is already matched as a whole word, by the test the Python function repeats.
pub fn query_entities(query: &str, kinds: &[String]) -> Vec<(String, String)> {
    if query.is_empty() || kinds.is_empty() {
        return Vec::new();
    }
    let mut found: Vec<(usize, &'static str, String)> = Vec::new();
    for e in extract(query, kinds) {
        let folded = e.value.to_ascii_lowercase();
        if !found
            .iter()
            .any(|(_, kind, value)| *kind == e.kind && *value == folded)
        {
            found.push((e.at, e.kind, folded));
        }
    }
    found.sort();
    found.truncate(MAX_QUERY_ENTITIES);
    found
        .into_iter()
        .map(|(_, kind, value)| (kind.to_owned(), value))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classes_are_pythons() {
        let class = |c: &str| Regex::new(&format!("^{c}$")).unwrap();
        let (space, digit, word) = (class(S), class(D), class(B));
        let cjk = |c: char| {
            matches!(c as u32,
                0x1100..=0x11ff | 0x3040..=0x30ff | 0x3130..=0x318f | 0x31f0..=0x31ff
                | 0x3400..=0x4dbf | 0x4e00..=0x9fff | 0xac00..=0xd7af | 0xf900..=0xfaff
                | 0xff66..=0xff9f)
        };
        for c in '\0'..=char::MAX {
            // The three classes agree wherever nothing distinguishes the letters of one block.
            if !(c as u32).is_multiple_of(7) && c as u32 > 0x3000 {
                continue;
            }
            let text = c.to_string();
            assert_eq!(space.is_match(&text).unwrap(), py::is_space(c), "{c:?}");
            assert_eq!(
                digit.is_match(&text).unwrap(),
                py::decimal_digit(c).is_some(),
                "{c:?}"
            );
            assert_eq!(
                word.is_match(&text).unwrap(),
                py::is_word(c) && !cjk(c),
                "{c:?}"
            );
        }
    }

    #[test]
    fn keys() {
        let kinds = ["date", "person", "technology"].map(String::from);
        let keys = |q: &str| {
            query_entities(q, &kinds)
                .into_iter()
                .map(|(k, v)| format!("{k}={v}"))
                .collect::<Vec<_>>()
        };
        assert_eq!(
            keys("javascript on 2026-11-10에 by Ada Lovelace"),
            [
                "technology=javascript",
                "date=2026-11-10",
                "person=ada lovelace"
            ]
        );
        assert_eq!(keys("digit storage"), [""; 0]);
        assert_eq!(
            keys("Jan 3rd, 2026 @alice에게 sqlite를 OpenSearch"),
            [
                "date=jan 3rd, 2026",
                "person=@alice",
                "technology=sqlite",
                "technology=opensearch"
            ]
        );
    }
}
