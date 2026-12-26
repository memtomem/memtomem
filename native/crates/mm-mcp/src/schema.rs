//! The shapes the MCP SDK checks request parameters against, per protocol era. A request that
//! does not fit is refused before its handler runs, whether or not the server serves the method.

use crate::args::{is_bool, is_int};
use crate::json::Json;

enum Shape {
    Any,
    Str,
    Int,
    Bool,
    Object,
    /// An object whose values have this shape.
    Map(&'static Shape),
    List(&'static Shape),
    OneOf(&'static [&'static str]),
    Model(&'static [Field]),
    Either(&'static [Shape]),
    /// Not `null`, even where the field is optional.
    Given(&'static Shape),
}

/// Name, shape, required. An optional field also takes `null`.
struct Field(&'static str, Shape, bool);

use Shape::*;

impl Shape {
    fn fits(&self, value: &Json) -> bool {
        match self {
            Any => true,
            Str => matches!(value, Json::Str(_)),
            Int => is_int(value),
            Bool => is_bool(value),
            Object => matches!(value, Json::Dict(_)),
            Map(inner) => match value {
                Json::Dict(items) => items.iter().all(|(_, v)| inner.fits(v)),
                _ => false,
            },
            List(inner) => match value {
                Json::List(items) => items.iter().all(|v| inner.fits(v)),
                _ => false,
            },
            OneOf(options) => value.as_str().is_some_and(|v| options.contains(&v)),
            Model(fields) => {
                matches!(value, Json::Dict(_))
                    && fields
                        .iter()
                        .all(|Field(name, shape, required)| match value.get(name) {
                            None => !required,
                            Some(Json::Null) if !required && !matches!(shape, Given(_)) => true,
                            Some(found) => shape.fits(found),
                        })
            }
            Either(arms) => arms.iter().any(|arm| arm.fits(value)),
            Given(inner) => inner.fits(value),
        }
    }
}

const TOKEN: Shape = Either(&[Str, Int]);
const LEVELS: Shape = OneOf(&[
    "alert",
    "critical",
    "debug",
    "emergency",
    "error",
    "info",
    "notice",
    "warning",
]);
/// A request that reaches a handler is checked a second time, against a model that takes no
/// `null` token; one for a method without a handler is not.
const META: Field = Field(
    "_meta",
    Model(&[Field("progressToken", Given(&TOKEN), false)]),
    false,
);
const LOOSE_META: Field = Field(
    "_meta",
    Model(&[Field("progressToken", TOKEN, false)]),
    false,
);
const ICON: Shape = Model(&[
    Field("mimeType", Str, false),
    Field("sizes", List(&Str), false),
    Field("src", Str, true),
    Field("theme", OneOf(&["light", "dark"]), false),
]);
const IMPLEMENTATION: Shape = Model(&[
    Field("description", Str, false),
    Field("icons", List(&ICON), false),
    Field("name", Str, true),
    Field("title", Str, false),
    Field("version", Str, true),
    Field("websiteUrl", Str, false),
]);
const ELICITATION: Field = Field(
    "elicitation",
    Model(&[Field("form", Object, false), Field("url", Object, false)]),
    false,
);
const EXPERIMENTAL: Field = Field("experimental", Map(&Object), false);
const SAMPLING: Field = Field(
    "sampling",
    Model(&[
        Field("context", Object, false),
        Field("tools", Object, false),
    ]),
    false,
);
const TASKS: Shape = Model(&[
    Field("cancel", Object, false),
    Field("list", Object, false),
    Field(
        "requests",
        Model(&[
            Field(
                "elicitation",
                Model(&[Field("create", Object, false)]),
                false,
            ),
            Field(
                "sampling",
                Model(&[Field("createMessage", Object, false)]),
                false,
            ),
        ]),
        false,
    ),
]);
const CAPABILITIES: Shape = Model(&[
    ELICITATION,
    EXPERIMENTAL,
    Field("extensions", Map(&Object), false),
    Field("roots", Model(&[Field("listChanged", Bool, false)]), false),
    SAMPLING,
    Field("tasks", TASKS, false),
]);
const MODERN_CAPABILITIES: Shape = Model(&[
    ELICITATION,
    EXPERIMENTAL,
    Field("extensions", Map(&Object), false),
    Field("roots", Object, false),
    SAMPLING,
]);
pub const PROTOCOL_KEY: &str = "io.modelcontextprotocol/protocolVersion";
pub const CAPABILITIES_KEY: &str = "io.modelcontextprotocol/clientCapabilities";
const MODERN_META: Field = Field(
    "_meta",
    Model(&[
        Field(CAPABILITIES_KEY, MODERN_CAPABILITIES, true),
        Field("io.modelcontextprotocol/clientInfo", IMPLEMENTATION, false),
        Field("io.modelcontextprotocol/logLevel", LEVELS, false),
        Field(PROTOCOL_KEY, Str, true),
        Field("progressToken", Given(&TOKEN), false),
    ]),
    true,
);
const ARGUMENT: Field = Field(
    "argument",
    Model(&[Field("name", Str, true), Field("value", Str, true)]),
    true,
);
const COMPLETION_CONTEXT: Field = Field(
    "context",
    Model(&[Field("arguments", Map(&Str), false)]),
    false,
);
const REFERENCE: Field = Field(
    "ref",
    Either(&[
        Model(&[
            Field("name", Str, true),
            Field("title", Str, false),
            Field("type", OneOf(&["ref/prompt"]), true),
        ]),
        Model(&[
            Field("type", OneOf(&["ref/resource"]), true),
            Field("uri", Str, true),
        ]),
    ]),
    true,
);
/// Answers to a question the server asked. This server asks none; the shape is still checked.
const INPUTS: Field = Field(
    "inputResponses",
    Map(&Either(&[
        Model(&[
            Field("content", Any, true),
            Field("model", Str, true),
            Field("role", OneOf(&["assistant", "user"]), true),
            Field("stopReason", Str, false),
        ]),
        Model(&[Field(
            "roots",
            List(&Model(&[
                Field("name", Str, false),
                Field("uri", Str, true),
            ])),
            true,
        )]),
        Model(&[
            Field("action", OneOf(&["accept", "cancel", "decline"]), true),
            Field("content", Object, false),
        ]),
    ])),
    false,
);
const NAME: Field = Field("name", Str, true);
const URI: Field = Field("uri", Str, true);
const ARGUMENTS: Field = Field("arguments", Object, false);
const PROMPT_ARGUMENTS: Field = Field("arguments", Map(&Str), false);
const CURSOR: Field = Field("cursor", Str, false);

/// What a method of the specification answers when its parameters are looked at.
#[derive(Debug, PartialEq, Eq)]
pub enum Fit {
    /// Not a method the specification defines.
    Unknown,
    /// Defined, but not in this era.
    OtherEra,
    Bad,
    Good,
}

/// Every version the handshake reaches has the same shapes.
pub fn handshake(method: &str, params: Option<&Json>) -> Fit {
    let shape = match method {
        "completion/complete" => Model(&[LOOSE_META, ARGUMENT, COMPLETION_CONTEXT, REFERENCE]),
        "initialize" => Model(&[
            META,
            Field("capabilities", CAPABILITIES, true),
            Field("clientInfo", IMPLEMENTATION, true),
            Field("protocolVersion", Str, true),
        ]),
        "logging/setLevel" => Model(&[LOOSE_META, Field("level", LEVELS, true)]),
        "ping" => Model(&[META]),
        "prompts/get" => Model(&[META, PROMPT_ARGUMENTS, INPUTS, NAME]),
        "prompts/list" | "resources/list" | "resources/templates/list" | "tools/list" => {
            Model(&[META, CURSOR])
        }
        "resources/read" => Model(&[META, INPUTS, URI]),
        "resources/subscribe" | "resources/unsubscribe" => Model(&[LOOSE_META, URI]),
        "tools/call" => Model(&[
            META,
            ARGUMENTS,
            INPUTS,
            NAME,
            Field("task", Model(&[Field("ttl", Int, false)]), false),
        ]),
        "server/discover" | "subscriptions/listen" => return Fit::OtherEra,
        _ => return Fit::Unknown,
    };
    let optional = method == "ping" || method.ends_with("/list");
    fit(&shape, params, optional)
}

pub fn modern(method: &str, params: Option<&Json>) -> Fit {
    let shape = match method {
        "completion/complete" => Model(&[MODERN_META, ARGUMENT, COMPLETION_CONTEXT, REFERENCE]),
        "prompts/get" => Model(&[MODERN_META, PROMPT_ARGUMENTS, INPUTS, NAME]),
        "prompts/list" | "resources/list" | "resources/templates/list" | "tools/list" => {
            Model(&[MODERN_META, CURSOR])
        }
        "resources/read" => Model(&[MODERN_META, INPUTS, URI]),
        "server/discover" => Model(&[MODERN_META]),
        "subscriptions/listen" => Model(&[
            MODERN_META,
            Field(
                "notifications",
                Model(&[
                    Field("promptsListChanged", Bool, false),
                    Field("resourceSubscriptions", List(&Str), false),
                    Field("resourcesListChanged", Bool, false),
                    Field("toolsListChanged", Bool, false),
                ]),
                true,
            ),
        ]),
        "tools/call" => Model(&[MODERN_META, ARGUMENTS, INPUTS, NAME]),
        "initialize"
        | "logging/setLevel"
        | "ping"
        | "resources/subscribe"
        | "resources/unsubscribe" => return Fit::OtherEra,
        _ => return Fit::Unknown,
    };
    fit(&shape, params, false)
}

fn fit(shape: &Shape, params: Option<&Json>, optional: bool) -> Fit {
    let good = match params {
        None => optional,
        Some(given) => shape.fits(given),
    };
    if good { Fit::Good } else { Fit::Bad }
}
