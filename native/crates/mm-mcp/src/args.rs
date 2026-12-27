//! The argument model FastMCP builds for a tool: `pre_parse_json`, pydantic's lax coercions and
//! the text of its `ValidationError`.

use crate::json::{Json, Reader, integer};
use crate::surface::{Action, Pack, Tool};
use crate::text::{len, str_repr};
use std::fmt::Write;

const DOCS: &str = "https://errors.pydantic.dev/2.14/v/";

/// Checked arguments, defaults filled in.
#[derive(Debug)]
pub struct Args(Vec<(String, Json)>);

impl Args {
    fn value(&self, name: &str) -> &Json {
        self.0
            .iter()
            .find(|(k, _)| k == name)
            .map_or(&Json::Null, |(_, v)| v)
    }

    /// An argument as it came, `Null` when there is none.
    pub fn given(&self, name: &str) -> &Json {
        self.value(name)
    }

    pub fn string(&self, name: &str) -> String {
        self.value(name).as_str().unwrap_or_default().to_owned()
    }

    pub fn optional(&self, name: &str) -> Option<String> {
        self.value(name).as_str().map(str::to_owned)
    }

    pub fn flag(&self, name: &str) -> bool {
        self.value(name) == &Json::Bool(true)
    }

    pub fn optional_flag(&self, name: &str) -> Option<bool> {
        match self.value(name) {
            Json::Bool(b) => Some(*b),
            _ => None,
        }
    }

    pub fn number(&self, name: &str) -> Option<f64> {
        match self.value(name) {
            Json::Float(f) => Some(*f),
            _ => None,
        }
    }

    /// An integer argument as it came: it can be wider than any Rust integer.
    pub fn int(&self, name: &str) -> &Json {
        self.value(name)
    }

    pub fn strings(&self, name: &str) -> Option<Vec<String>> {
        match self.value(name) {
            Json::List(items) => Some(
                items
                    .iter()
                    .filter_map(|i| i.as_str().map(str::to_owned))
                    .collect(),
            ),
            _ => None,
        }
    }

    pub fn dicts(&self, name: &str) -> Vec<&[(String, Json)]> {
        let Json::List(items) = self.value(name) else {
            return Vec::new();
        };
        let dicts = items.iter().filter_map(|item| match item {
            Json::Dict(fields) => Some(fields.as_slice()),
            _ => None,
        });
        dicts.collect()
    }

    pub fn dict(&self, name: &str) -> Option<&[(String, Json)]> {
        match self.value(name) {
            Json::Dict(items) => Some(items),
            _ => None,
        }
    }
}

#[derive(Debug, PartialEq)]
enum Kind {
    Str,
    Int,
    Float,
    Bool,
    /// `StrictBool`: a tool outside the core takes no other spelling of a boolean.
    StrictBool,
    Strings,
    Dicts,
    Dict,
    Choice(Vec<String>),
}

/// The type an argument's JSON schema describes, and whether `None` is allowed.
fn kind(schema: &Json) -> (Kind, bool) {
    if let Some(Json::List(arms)) = schema.get("anyOf") {
        let null = |arm: &&Json| arm.get("type").and_then(Json::as_str) == Some("null");
        let arm = arms.iter().find(|a| !null(a)).unwrap_or(schema);
        return (kind(arm).0, arms.iter().any(|a| null(&a)));
    }
    if let Some(Json::List(values)) = schema.get("enum") {
        return (
            Kind::Choice(values.iter().map(Json::py_str).collect()),
            false,
        );
    }
    let kind = match schema.get("type").and_then(Json::as_str) {
        Some("integer") => Kind::Int,
        Some("number") => Kind::Float,
        Some("boolean") => Kind::Bool,
        Some("array") => match schema.get("items").and_then(|i| i.get("type")) {
            Some(Json::Str(item)) if item == "object" => Kind::Dicts,
            _ => Kind::Strings,
        },
        Some("object") => Kind::Dict,
        _ => Kind::Str,
    };
    (kind, false)
}

struct Problem {
    place: String,
    message: String,
    kind: &'static str,
    input: Json,
}

/// `validate_arguments`: the checked arguments, or the reply text of the error.
pub fn check(tool: &Tool, given: &[(String, Json)]) -> Result<Args, String> {
    let mut given = given.to_vec();
    for (name, value) in &mut given {
        let Some((_, schema)) = tool.properties.iter().find(|(k, _)| k == name) else {
            continue;
        };
        if let Json::Str(text) = value
            && kind(schema) != (Kind::Str, false)
            && let Some(parsed @ (Json::Null | Json::List(_) | Json::Dict(_))) =
                Reader::PYTHON.parse(text)
        {
            *value = parsed;
        }
    }
    let mut checked = Vec::with_capacity(tool.properties.len());
    let mut problems = Vec::new();
    for (name, schema) in &tool.properties {
        let value = match given.iter().find(|(k, _)| k == name) {
            Some((_, value)) => {
                let kind = match kind(schema) {
                    (Kind::Bool, nullable) if tool.pack != Pack::Core => {
                        (Kind::StrictBool, nullable)
                    }
                    lax => lax,
                };
                coerce(name, value, kind, &mut problems)
            }
            None if tool.required.contains(name) => {
                problems.push(Problem {
                    place: name.clone(),
                    message: "Field required".into(),
                    kind: "missing",
                    input: Json::Dict(given.clone()),
                });
                Json::Null
            }
            None => schema.get("default").cloned().unwrap_or(Json::Null),
        };
        checked.push((name.clone(), value));
    }
    if problems.is_empty() {
        Ok(Args(checked))
    } else {
        Err(report(&tool.name, &problems))
    }
}

/// Why the arguments of a `mem_do` action were not taken.
pub enum Unfit {
    /// Python's answer.
    Reply(String),
    /// Python runs the action with the value, and what it does then is its own.
    Python(String),
}

/// What `mem_do` answers to a `TypeError`.
pub fn bad_parameter(action: &str, why: &str) -> String {
    format!(
        "Error: invalid parameter for action '{action}' — {why}. Use action='help' with \
         params={{\"action\": \"{action}\"}} for its parameters."
    )
}

/// `validate_action_params` and what `mem_do` makes of its errors. The function behind an action
/// gets its parameters as they came, so a value of another type than declared is Python's.
pub fn for_action(action: &Action, given: &[(String, Json)]) -> Result<Args, Unfit> {
    const MAX_NAME: usize = 64;
    let bad = |why: String| Unfit::Reply(bad_parameter(&action.name, &why));
    let longest = given.iter().map(|(name, _)| len(name)).max().unwrap_or(0);
    if longest > MAX_NAME {
        return Err(bad(format!(
            "a parameter name is {longest} characters; registered names are at most {MAX_NAME}"
        )));
    }
    if given.iter().any(|(name, _)| name == "ctx") {
        return Err(Unfit::Python("a parameter named ctx".into()));
    }
    let declared = |name: &str| action.params.iter().find(|p| p.name == name);
    for (name, value) in given {
        let Some(param) = declared(name) else {
            continue;
        };
        let is_boolean = param
            .kind
            .split(" = ")
            .next()
            .unwrap_or("")
            .contains("bool");
        if is_boolean && !matches!(value, Json::Bool(_)) {
            let shown = describe(value).ok_or_else(|| Unfit::Python("a long value".into()))?;
            return Err(Unfit::Reply(format!(
                "error: {name} must be a literal boolean (true/false), got {shown}"
            )));
        }
    }
    let mut out = Vec::with_capacity(action.params.len());
    for param in &action.params {
        let (kind, default) = match param.kind.split_once(" = ") {
            Some((kind, default)) => (kind, Some(default)),
            None => (param.kind.as_str(), None),
        };
        let value = match (given.iter().find(|(name, _)| *name == param.name), default) {
            (Some((_, value)), _) => {
                // The one parameter that works with a value of any type.
                let any = (action.name.as_str(), param.name.as_str()) == ("config", "value");
                if !any && !fits(kind, value) {
                    let name = &param.name;
                    return Err(Unfit::Python(format!("{name} is not of the declared type")));
                }
                match value {
                    Json::Int(n) if kind.starts_with("float") => Json::Float(*n as f64),
                    _ => value.clone(),
                }
            }
            (None, Some(default)) => {
                literal(default, kind).ok_or_else(|| Unfit::Python(param.kind.clone()))?
            }
            // `Signature.bind` names the first missing parameter before an unknown one.
            (None, None) => {
                return Err(bad(format!(
                    "missing a required argument: {}",
                    str_repr(&param.name)
                )));
            }
        };
        out.push((param.name.clone(), value));
    }
    if let Some((name, _)) = given.iter().find(|(name, _)| declared(name).is_none()) {
        return Err(bad(format!(
            "got an unexpected keyword argument {}",
            str_repr(name)
        )));
    }
    Ok(Args(out))
}

/// A value of the declared type, which the function then uses as it is.
fn fits(kind: &str, value: &Json) -> bool {
    kind.split(" | ").any(|kind| match kind {
        "None" => value.is_null(),
        "bool" => matches!(value, Json::Bool(_)),
        "int" => matches!(value, Json::Int(_)),
        "float" => matches!(value, Json::Int(_) | Json::Float(_)),
        "list[str]" => {
            matches!(value, Json::List(items) if items.iter().all(|i| i.as_str().is_some()))
        }
        "list[dict]" => {
            matches!(value, Json::List(items) if items.iter().all(|i| matches!(i, Json::Dict(_))))
        }
        "dict" => matches!(value, Json::Dict(_)),
        _ => value.as_str().is_some(),
    })
}

/// A default as the help page prints it.
fn literal(text: &str, kind: &str) -> Option<Json> {
    match text {
        "None" => Some(Json::Null),
        "True" => Some(Json::Bool(true)),
        "False" => Some(Json::Bool(false)),
        _ => match text.strip_prefix('\'').and_then(|t| t.strip_suffix('\'')) {
            Some(text) => Some(Json::str(text)),
            None if kind.starts_with("float") => text.parse().ok().map(Json::Float),
            None => text.parse().ok().map(Json::Int),
        },
    }
}

/// `describe_value`, for what is short enough to be shown.
fn describe(value: &Json) -> Option<String> {
    const MAX_SHOWN: usize = 64;
    let kind = value.type_name();
    let items = match value {
        Json::List(items) => Some(items.len()),
        Json::Dict(items) => Some(items.len()),
        _ => None,
    };
    if let Some(n) = items {
        return Some(format!(
            "{kind} of {n} item{}",
            if n == 1 { "" } else { "s" }
        ));
    }
    let shown = value.repr();
    if len(&shown) <= MAX_SHOWN {
        return Some(format!("{kind} {shown}"));
    }
    value
        .as_str()
        .map(|text| format!("{kind} of {} characters", len(text)))
}

fn report(tool: &str, problems: &[Problem]) -> String {
    let count = problems.len();
    let plural = if count == 1 { "" } else { "s" };
    let mut out = format!(
        "Error executing tool {tool}: {count} validation error{plural} for {tool}Arguments"
    );
    for p in problems {
        let _ = write!(
            out,
            "\n{}\n  {} [type={}, input_value={}, input_type={}]\n    For further information visit {DOCS}{}",
            p.place,
            p.message,
            p.kind,
            shorten(&p.input.repr()),
            p.input.type_name(),
            p.kind,
        );
    }
    out
}

/// pydantic-core cuts a long `repr` in the middle, counting bytes.
fn shorten(repr: &str) -> String {
    const LIMIT: usize = 50;
    if repr.len() <= LIMIT {
        return repr.to_owned();
    }
    let mut head = LIMIT.div_ceil(2);
    while !repr.is_char_boundary(head) {
        head -= 1;
    }
    let mut tail = repr.len() - (LIMIT / 2 - 1);
    while !repr.is_char_boundary(tail) {
        tail += 1;
    }
    format!("{}...{}", &repr[..head], &repr[tail..])
}

fn coerce(
    name: &str,
    value: &Json,
    (kind, nullable): (Kind, bool),
    out: &mut Vec<Problem>,
) -> Json {
    if nullable && value.is_null() {
        return Json::Null;
    }
    let mut fail = |place: String, message: &str, kind: &'static str, input: &Json| {
        out.push(Problem {
            place,
            message: message.into(),
            kind,
            input: input.clone(),
        });
        Json::Null
    };
    let here = || name.to_owned();
    match kind {
        Kind::Str => match value {
            Json::Str(_) => value.clone(),
            _ => fail(
                here(),
                "Input should be a valid string",
                "string_type",
                value,
            ),
        },
        Kind::Choice(options) => {
            if value
                .as_str()
                .is_some_and(|v| options.iter().any(|o| o == v))
            {
                return value.clone();
            }
            let quoted: Vec<String> = options.iter().map(|o| format!("'{o}'")).collect();
            let listed = match quoted.split_last() {
                Some((last, rest)) if !rest.is_empty() => format!("{} or {last}", rest.join(", ")),
                _ => quoted.concat(),
            };
            fail(
                here(),
                &format!("Input should be {listed}"),
                "literal_error",
                value,
            )
        }
        Kind::Int => match int(value) {
            Ok(found) => found,
            Err((message, kind)) => fail(here(), message, kind, value),
        },
        Kind::Float => match float(value) {
            Ok(found) => Json::Float(found),
            Err((message, kind)) => fail(here(), message, kind, value),
        },
        Kind::StrictBool if !matches!(value, Json::Bool(_)) => {
            let message = "Input should be a valid boolean";
            fail(here(), message, "bool_type", value)
        }
        Kind::Bool | Kind::StrictBool => match boolean(value) {
            Ok(found) => Json::Bool(found),
            Err((message, kind)) => fail(here(), message, kind, value),
        },
        Kind::Dict => match value {
            Json::Dict(_) => value.clone(),
            _ => fail(
                here(),
                "Input should be a valid dictionary",
                "dict_type",
                value,
            ),
        },
        Kind::Strings => match value {
            Json::List(items) => {
                for (i, item) in items.iter().enumerate() {
                    if item.as_str().is_none() {
                        let place = format!("{name}.{i}");
                        fail(place, "Input should be a valid string", "string_type", item);
                    }
                }
                value.clone()
            }
            _ => fail(here(), "Input should be a valid list", "list_type", value),
        },
        Kind::Dicts => match value {
            Json::List(items) => {
                for (i, item) in items.iter().enumerate() {
                    if !matches!(item, Json::Dict(_)) {
                        let place = format!("{name}.{i}");
                        fail(
                            place,
                            "Input should be a valid dictionary",
                            "dict_type",
                            item,
                        );
                    }
                }
                value.clone()
            }
            _ => fail(here(), "Input should be a valid list", "list_type", value),
        },
    }
}

type Coerced<T> = Result<T, (&'static str, &'static str)>;

fn int(value: &Json) -> Coerced<Json> {
    const SIZE: (&str, &str) = (
        "Unable to parse input string as an integer, exceeded maximum size",
        "int_parsing_size",
    );
    match value {
        Json::Int(_) | Json::Big(_) => Ok(value.clone()),
        Json::Bool(b) => Ok(Json::Int(i64::from(*b))),
        Json::Float(f) if !f.is_finite() => {
            Err(("Input should be a finite number", "finite_number"))
        }
        Json::Float(f) if f.fract() != 0.0 => Err((
            "Input should be a valid integer, got a number with a fractional part",
            "int_from_float",
        )),
        Json::Float(f) if *f > i64::MIN as f64 && *f < i64::MAX as f64 => Ok(Json::Int(*f as i64)),
        Json::Float(_) => Err(SIZE),
        Json::Str(s) => {
            let text = s.trim();
            if text.len() > 4300 {
                return Err(SIZE);
            }
            int_digits(text).map(|d| integer(&d)).ok_or((
                "Input should be a valid integer, unable to parse string as an integer",
                "int_parsing",
            ))
        }
        _ => Err(("Input should be a valid integer", "int_type")),
    }
}

/// An integer from text that arrives outside a JSON document, such as a query string.
pub fn int_text(text: &str) -> Option<Json> {
    int(&Json::str(text)).ok()
}

pub fn float_text(text: &str) -> Option<f64> {
    float(&Json::str(text)).ok()
}

/// Whether pydantic reads the value as an integer, or as a boolean.
pub fn is_int(value: &Json) -> bool {
    int(value).is_ok()
}

pub fn is_bool(value: &Json) -> bool {
    boolean(value).is_ok()
}

/// Whether pydantic reads the value as `True`.
pub fn is_true(value: &Json) -> bool {
    boolean(value) == Ok(true)
}

/// The digits of `int(text)`.
pub fn python_int(text: &str) -> Option<String> {
    let text = mm_core::py::strip(text);
    let ascii: String = text
        .chars()
        .map(|c| {
            crate::text::decimal(c)
                .and_then(|d| char::from_digit(d, 10))
                .unwrap_or(c)
        })
        .collect();
    int_digits(&ascii).filter(|_| !text.contains('.') && text.rfind('-').unwrap_or(0) == 0)
}

/// The digits of an integer literal: a sign, single underscores between digits, and a fraction
/// of zeros are allowed.
fn int_digits(text: &str) -> Option<String> {
    let whole = match text.split_once('.') {
        Some((whole, zeros)) if !zeros.is_empty() && zeros.bytes().all(|b| b == b'0') => whole,
        Some(_) => return None,
        None => text,
    };
    let (mut sign, mut digits) = match whole.strip_prefix('-') {
        Some(rest) => ("-", rest),
        None => ("", whole.strip_prefix('+').unwrap_or(whole)),
    };
    // Leading zeros go before the sign is read, so pydantic takes `0-7` for -7.
    if sign.is_empty() && digits.starts_with('0') && !digits.ends_with('_') {
        let rest = digits.trim_start_matches(['0', '_']);
        digits = if rest.is_empty() { "0" } else { rest };
        if let Some(rest) = digits.strip_prefix('-') {
            (sign, digits) = ("-", rest.strip_prefix('_').unwrap_or(rest));
            if digits.starts_with('0') && digits != "0" {
                return None;
            }
        }
    }
    let digits = without_underscores(digits)?;
    digits
        .bytes()
        .all(|b| b.is_ascii_digit())
        .then(|| format!("{sign}{digits}"))
}

fn without_underscores(digits: &str) -> Option<String> {
    let bad = digits.is_empty()
        || digits.starts_with('_')
        || digits.ends_with('_')
        || digits.contains("__");
    (!bad).then(|| digits.replace('_', ""))
}

fn float(value: &Json) -> Coerced<f64> {
    match value {
        Json::Float(f) => Ok(*f),
        Json::Int(i) => Ok(*i as f64),
        Json::Big(s) => Ok(s.parse().unwrap_or(f64::NAN)),
        Json::Bool(b) => Ok(f64::from(u8::from(*b))),
        Json::Str(s) => {
            // Surrounding space is allowed only without underscores.
            let parsed = if s.contains('_') {
                without_underscores(s).and_then(|t| t.parse().ok())
            } else {
                s.trim().parse().ok()
            };
            parsed.ok_or((
                "Input should be a valid number, unable to parse string as a number",
                "float_parsing",
            ))
        }
        _ => Err(("Input should be a valid number", "float_type")),
    }
}

fn boolean(value: &Json) -> Coerced<bool> {
    const PARSING: (&str, &str) = (
        "Input should be a valid boolean, unable to interpret input",
        "bool_parsing",
    );
    match value {
        Json::Bool(b) => Ok(*b),
        Json::Int(0) => Ok(false),
        Json::Int(1) => Ok(true),
        Json::Float(0.0) => Ok(false),
        Json::Float(1.0) => Ok(true),
        Json::Int(_) => Err(PARSING),
        Json::Str(s) => match s.to_ascii_lowercase().as_str() {
            "0" | "off" | "f" | "false" | "n" | "no" => Ok(false),
            "1" | "on" | "t" | "true" | "y" | "yes" => Ok(true),
            _ => Err(PARSING),
        },
        _ => Err(("Input should be a valid boolean", "bool_type")),
    }
}
