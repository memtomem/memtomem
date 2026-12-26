//! One JSON line `[operation, value]` in, one JSON string out: the text functions that
//! `tests/parity-mcp/text_fuzz.py` compares with CPython and pydantic.

use mm_mcp::json::{Json, Reader};
use mm_mcp::{args, dates, text};
use std::io::BufRead;

fn answer(operation: &str, value: &Json) -> Option<String> {
    let given = value.as_str().unwrap_or_default();
    let bound = |end| {
        dates::parse_recall_date(given, end)
            .ok()
            .map(|d| d.isoformat())
    };
    match operation {
        "since" => bound(false),
        "until" => bound(true),
        "iso" => dates::DateTime::parse(given).map(|d| d.isoformat()),
        "int" => args::int_text(given).map(|j| j.repr()),
        "float" => args::float_text(given).map(text::float_repr),
        "repr" => Some(text::str_repr(given)),
        "scrub" => Some(text::scrub(given)),
        "digits" => {
            let Json::Float(f) = value else { return None };
            let rounded = text::float_repr(text::round(*f, 4));
            let shortest = text::float_repr(*f);
            Some(format!("{shortest} {f:.2} {f:.4} {f:.0} {rounded}"))
        }
        "dumps" => Some(format!(
            "{}|{}|{}",
            value.dumps(true),
            value.dumps(false),
            value.dumps_indented()
        )),
        "loads" => Reader::PYTHON.parse(given).map(|j| j.repr()),
        _ => None,
    }
}

fn main() {
    for line in std::io::stdin().lock().lines().map_while(Result::ok) {
        let Some(Json::List(ask)) = Reader::PYTHON.parse(&line) else {
            panic!("not a request: {line}");
        };
        let operation = ask[0].as_str().unwrap_or_default();
        let found = answer(operation, &ask[1]).unwrap_or_else(|| "!".into());
        println!("{}", Json::Str(found).dumps(true));
    }
}
