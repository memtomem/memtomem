//! The stdio MCP server: the protocol, the core tools, and the hand-off of everything else to a
//! Python memtomem server.

#[doc(hidden)]
pub mod args;
pub mod backend;
#[doc(hidden)]
pub mod dates;
pub mod entry;
mod forward;
mod instance;
pub mod json;
mod protocol;
mod schema;
mod server;
mod surface;
#[doc(hidden)]
pub mod text;
mod text_tables;
pub mod tools;
mod uri;

#[cfg(test)]
mod tests;
