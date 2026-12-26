//! `inference_endpoints.py` for the two components this crate dials.
//!
//! httpx accepts many spellings of a URL, and what it takes for the host decides where a key and
//! note text go. Only plain ones are read here; any other goes to the Python program.

use crate::error::{EmbedError, Kind, Result};
use std::collections::HashSet;
use std::net::IpAddr;
use std::sync::{Mutex, PoisonError};

pub const OPENAI_DEFAULT: &str = "https://api.openai.com";
pub const OLLAMA_DEFAULT: &str = "http://localhost:11434";
pub const COHERE: &str = "https://api.cohere.ai";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Endpoint {
    pub scheme: String,
    pub host: String,
    pub port: Option<u16>,
    /// Without a trailing slash.
    pub path: String,
}

impl Endpoint {
    /// `scheme://host[:port][/path]`.
    pub fn parse(url: &str) -> Result<Self> {
        let unusual = || {
            EmbedError::unsupported(
                "this embedding.base_url has a form that only the Python program reads \
                 (a user name, a query, or characters outside plain ASCII)",
            )
        };
        let invalid = || {
            EmbedError::new(
                Kind::Embedding,
                "The configured base_url is not a valid URL: it needs http:// or https:// and a host. \
                 Percent-encode @, /, ? and # in a user name or password, and @ after the host (%40)",
            )
        };
        let (scheme, rest) = url.split_once("://").ok_or_else(invalid)?;
        let scheme = scheme.to_ascii_lowercase();
        if scheme != "http" && scheme != "https" {
            return Err(invalid());
        }
        let plain = |c: char| c.is_ascii_alphanumeric() || "-._~%!$&'()*+,;=:/[]".contains(c);
        if !rest.chars().all(plain) {
            return Err(unusual());
        }
        let (authority, path) = match rest.find('/') {
            Some(at) => rest.split_at(at),
            None => (rest, ""),
        };
        let (host, port) = match authority.strip_prefix('[') {
            Some(inner) => {
                let (host, after) = inner.split_once(']').ok_or_else(unusual)?;
                host.parse::<std::net::Ipv6Addr>().map_err(|_| unusual())?;
                (
                    host.to_owned(),
                    after
                        .strip_prefix(':')
                        .or(after.is_empty().then_some(""))
                        .ok_or_else(unusual)?,
                )
            }
            None => {
                let (host, port) = authority.split_once(':').unwrap_or((authority, ""));
                (host.to_ascii_lowercase(), port)
            }
        };
        if host.is_empty() {
            return Err(invalid());
        }
        let named = |c: char| c.is_ascii_alphanumeric() || "-._:".contains(c);
        if !host.chars().all(named)
            || path.contains("//")
            || path.split('/').any(|s| s == "." || s == "..")
        {
            return Err(unusual());
        }
        let port = match port {
            "" => None,
            digits if digits.bytes().all(|b| b.is_ascii_digit()) => {
                Some(digits.parse().map_err(|_| unusual())?)
            }
            _ => return Err(unusual()),
        };
        let port = port.filter(|p| *p != if scheme == "http" { 80 } else { 443 });
        Ok(Self {
            scheme,
            host,
            port,
            path: path.trim_end_matches('/').to_owned(),
        })
    }

    /// `embedding_base_url`: OpenAI-compatible servers print their address with the `/v1` that
    /// the request adds itself.
    pub fn embedding(provider: &str, base_url: &str) -> Result<Self> {
        if provider != "openai" {
            return Self::parse(if base_url.is_empty() {
                OLLAMA_DEFAULT
            } else {
                base_url
            });
        }
        let mut endpoint = Self::parse(if base_url.is_empty() {
            OPENAI_DEFAULT
        } else {
            base_url
        })?;
        if let Some(trimmed) = endpoint.path.strip_suffix("/v1") {
            endpoint.path = trimmed.trim_end_matches('/').to_owned();
        }
        Ok(endpoint)
    }

    fn shown_host(&self) -> String {
        let host = if self.host.contains(':') {
            format!("[{}]", self.host)
        } else {
            self.host.clone()
        };
        self.port
            .map_or(host.clone(), |port| format!("{host}:{port}"))
    }

    pub fn origin(&self) -> String {
        format!("{}://{}", self.scheme, self.shown_host())
    }

    pub fn url(&self, path: &str) -> String {
        format!("{}{}{path}", self.origin(), self.path)
    }

    /// Loopback names and addresses only; no lookup.
    pub fn is_loopback(&self) -> bool {
        let name = self.host.trim_end_matches('.');
        name == "localhost"
            || name.ends_with(".localhost")
            || name.parse::<IpAddr>().is_ok_and(|ip| match ip {
                IpAddr::V4(ip) => ip.is_loopback(),
                IpAddr::V6(ip) => ip
                    .to_ipv4_mapped()
                    .map_or(ip.is_loopback(), |v4| v4.is_loopback()),
            })
    }

    /// Says once per process that note text leaves the machine.
    pub fn announce(&self, component: &str, provider: &str, sends: &str) {
        static ANNOUNCED: Mutex<Option<HashSet<String>>> = Mutex::new(None);
        if self.is_loopback() {
            return;
        }
        let line = format!(
            "{component} provider {provider} sends {sends} to {}",
            self.shown_host()
        );
        let mut seen = ANNOUNCED.lock().unwrap_or_else(PoisonError::into_inner);
        if seen.get_or_insert_default().insert(line.clone()) {
            crate::warn::warn(&format!("Remote inference: {line}"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn v1_is_added_once() {
        let url = |base: &str| {
            Endpoint::embedding("openai", base)
                .unwrap()
                .url("/v1/embeddings")
        };
        assert_eq!(url(""), "https://api.openai.com/v1/embeddings");
        assert_eq!(
            url("https://openrouter.ai/api/v1/"),
            "https://openrouter.ai/api/v1/embeddings"
        );
        assert_eq!(
            url("http://localhost:8000"),
            "http://localhost:8000/v1/embeddings"
        );
        assert_eq!(url("https://h/p/v1/v1"), "https://h/p/v1/v1/embeddings");
    }

    #[test]
    fn an_unusual_url_is_not_dialled() {
        let kind = |url: &str| Endpoint::parse(url).unwrap_err().kind;
        for url in [
            "https://alice:12/34@host",
            "https://u:p@host",
            "https://host\\token",
            "https://h?key=1",
        ] {
            assert_eq!(kind(url), Kind::NotSupportedNatively, "{url}");
        }
        for url in ["localhost:11434", "ftp://x", "https://"] {
            assert_eq!(kind(url), Kind::Embedding, "{url}");
        }
    }

    #[test]
    fn loopback_is_literal() {
        let loopback = |url: &str| Endpoint::parse(url).unwrap().is_loopback();
        assert!(
            loopback("http://LOCALHOST:1")
                && loopback("http://127.8.0.1")
                && loopback("http://[::1]:9")
        );
        assert!(loopback("http://[::ffff:127.0.0.1]"));
        assert!(!loopback("http://localhost.example.com") && !loopback("http://10.0.0.1"));
    }
}
