//! The stdio MCP server: the protocol, the core tools, and the hand-off of everything else to a
//! Python memtomem server.

#[doc(hidden)]
pub mod args;
pub mod backend;
#[doc(hidden)]
pub mod dates;
pub mod entry;
mod forward;
pub mod json;
use mm_core::names;
mod protocol;
mod schema;
pub mod server;
pub mod state;
mod surface;
#[doc(hidden)]
pub mod text;
mod text_tables;
pub mod tools;
mod uri;

#[cfg(test)]
mod tests;
