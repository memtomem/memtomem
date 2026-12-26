//! One blocking HTTP client. TLS and its trust store are the operating system's, or rustls with
//! the system's certificates on Linux, so a company's own CA works.

use std::time::Duration;
use ureq::tls::{RootCerts, TlsConfig, TlsProvider};
use ureq::{Agent, Proxy};

fn env(name: &str) -> Option<String> {
    [name.to_lowercase(), name.to_uppercase()]
        .iter()
        .find_map(|n| std::env::var(n).ok().filter(|v| !v.is_empty()))
}

/// Whether `NO_PROXY` exempts `host`, matching as httpx does.
fn exempt(no_proxy: &str, host: &str) -> bool {
    no_proxy
        .split(',')
        .map(str::trim)
        .filter(|e| !e.is_empty())
        .any(|entry| {
            let entry = entry.rsplit("://").next().unwrap_or(entry).to_lowercase();
            let entry = entry.trim_start_matches('[').trim_end_matches(']');
            let host = host.to_lowercase();
            entry == "*" || host == entry || {
                let suffix = entry.trim_start_matches('.');
                suffix.parse::<std::net::IpAddr>().is_err()
                    && suffix != "localhost"
                    && host.ends_with(&format!(".{suffix}"))
            }
        })
}

/// The proxy for `scheme://host`: that scheme's variable, then `ALL_PROXY`.
fn proxy_url(scheme: &str, host: &str) -> Option<String> {
    if env("no_proxy").is_some_and(|list| exempt(&list, host)) {
        return None;
    }
    // A CGI server sets HTTP_PROXY from a request header, so only the lower case counts there.
    let cgi = scheme == "http" && std::env::var_os("REQUEST_METHOD").is_some();
    let own = if cgi {
        std::env::var("http_proxy").ok()
    } else {
        env(&format!("{scheme}_proxy"))
    };
    let url = own.filter(|v| !v.is_empty()).or_else(|| env("all_proxy"))?;
    Some(if url.contains("://") {
        url
    } else {
        format!("http://{url}")
    })
}

pub struct Timeouts {
    pub connect: Duration,
    /// Between two reads, so a stalled transfer ends and a long one does not.
    pub read: Duration,
}

/// An agent that follows no redirect and returns every status as a response.
pub fn agent(scheme: &str, host: &str, timeouts: &Timeouts) -> Result<Agent, String> {
    let proxy = match proxy_url(scheme, host) {
        // The message must not quote the value: it can hold a password.
        Some(url) => Some(Proxy::new(&url).map_err(|_| {
            "The HTTP client could not be built: a URL in its settings, such as a proxy \
             from the environment, is not valid"
                .to_owned()
        })?),
        None => None,
    };
    #[cfg(target_os = "linux")]
    let tls = {
        use std::sync::Arc;
        TlsConfig::builder()
            .provider(TlsProvider::Rustls)
            .unversioned_rustls_crypto_provider(Arc::new(rustls::crypto::ring::default_provider()))
    };
    #[cfg(not(target_os = "linux"))]
    let tls = TlsConfig::builder().provider(TlsProvider::NativeTls);
    Ok(Agent::config_builder()
        .tls_config(tls.root_certs(RootCerts::PlatformVerifier).build())
        .proxy(proxy)
        .max_redirects(0)
        .max_redirects_will_error(false)
        .http_status_as_error(false)
        .timeout_connect(Some(timeouts.connect))
        .timeout_resolve(Some(timeouts.connect))
        .timeout_recv_response(Some(timeouts.read))
        .timeout_per_read(Some(timeouts.read))
        .timeout_per_write(Some(timeouts.read))
        .user_agent(concat!("memtomem/", env!("CARGO_PKG_VERSION")))
        .build()
        .new_agent())
}

/// Whether the request never reached a server.
pub fn is_connect_error(error: &ureq::Error) -> bool {
    match error {
        ureq::Error::HostNotFound | ureq::Error::ConnectionFailed => true,
        ureq::Error::Timeout(t) => matches!(t, ureq::Timeout::Connect | ureq::Timeout::Resolve),
        ureq::Error::Io(e) => matches!(
            e.kind(),
            std::io::ErrorKind::ConnectionRefused
                | std::io::ErrorKind::HostUnreachable
                | std::io::ErrorKind::NetworkUnreachable
                | std::io::ErrorKind::AddrNotAvailable
        ),
        _ => false,
    }
}

pub fn is_timeout(error: &ureq::Error) -> bool {
    match error {
        ureq::Error::Timeout(_) => !is_connect_error(error),
        ureq::Error::Io(e) => e.kind() == std::io::ErrorKind::TimedOut,
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::exempt;

    #[test]
    fn no_proxy_matches_as_httpx_does() {
        assert!(exempt("example.com", "example.com"));
        assert!(exempt("example.com", "a.example.com"));
        assert!(!exempt("example.com", "badexample.com"));
        assert!(!exempt("localhost", "a.localhost"));
        assert!(exempt("a, *", "anything"));
        assert!(exempt("127.0.0.1", "127.0.0.1"));
        assert!(!exempt("", "x"));
    }
}
