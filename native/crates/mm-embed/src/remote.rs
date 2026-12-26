//! Providers reached over HTTP: Ollama, OpenAI-compatible servers, and Cohere's reranker.

use crate::config::{EmbeddingSettings, RerankSettings};
use crate::endpoint::{COHERE, Endpoint};
use crate::error::{EmbedError, Kind, Result};
use crate::http::{self, Timeouts};
use crate::identity;
use crate::warn::warn;
use mm_core::embed::{Embedder, EmbeddingIdentity, Reranker};
use mm_core::model::SearchResult;
use mm_core::py;
use serde_json::{Value, json};
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, SystemTime};
use ureq::Agent;

/// Larger than any batch of vectors, so that a broken server cannot fill the memory.
const MAX_REPLY: u64 = 1 << 30;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Provider {
    Ollama,
    OpenAi,
}

/// The vectors of one batch.
type Rows = Result<Vec<Vec<f32>>>;

enum Failure {
    Connect(String),
    Timeout(String),
    /// 429 or 5xx, with the server's `Retry-After` in seconds.
    Transient {
        status: u16,
        retry_after: Option<f64>,
    },
    Status(u16),
    Transport(String),
    Reply(String),
}

fn status_text(status: u16, origin: &str) -> String {
    let phrase = ureq::http::StatusCode::from_u16(status)
        .ok()
        .and_then(|s| s.canonical_reason());
    match phrase {
        Some(phrase) => format!("HTTP {status} {phrase} from {origin}"),
        None => format!("HTTP {status} from {origin}"),
    }
}

/// Seconds, or an HTTP date.
fn retry_after(value: Option<&str>) -> Option<f64> {
    let value = value?;
    if let Ok(seconds) = py::strip(value).parse::<f64>() {
        return Some(seconds).filter(|s| s.is_finite());
    }
    let at = http_date(value)?;
    let now = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .ok()?
        .as_secs_f64();
    Some((at - now).max(0.0))
}

/// `Sun, 06 Nov 1994 08:49:37 GMT` as Unix seconds.
fn http_date(value: &str) -> Option<f64> {
    let mut words = value.split(' ').filter(|w| !w.is_empty()).skip(1);
    let day: i64 = words.next()?.parse().ok()?;
    let name = words.next()?;
    let names = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    let month = names.iter().position(|m| *m == name)? as i64 + 1;
    let year: i64 = words.next()?.parse().ok()?;
    let mut clock = words.next()?.split(':').map(|p| p.parse::<i64>().ok());
    let (h, m, s) = (clock.next()??, clock.next()??, clock.next()??);
    if !(1970..=9999).contains(&year) || !(1..=31).contains(&day) {
        return None;
    }
    // Days from the civil calendar, with the year starting in March.
    let y = if month <= 2 { year - 1 } else { year };
    let day_of_year = (153 * ((month + 9) % 12) + 2) / 5 + day - 1;
    let days = 365 * y + y / 4 - y / 100 + y / 400 + day_of_year - 719_468;
    Some((days * 86_400 + h * 3600 + m * 60 + s) as f64)
}

/// `check_headers`: the usual cause is a key copied with its line break.
fn bearer(api_key: &str) -> std::result::Result<String, String> {
    let value = format!("Bearer {api_key}");
    if value.trim() != value
        || !value
            .bytes()
            .all(|b| b == b'\t' || (b' '..=b'~').contains(&b))
    {
        return Err(
            "The Authorization header cannot be sent: the configured API key has a line break, \
                    a space at an end, or a character outside ASCII"
                .into(),
        );
    }
    Ok(value)
}

fn post(
    agent: &Agent,
    url: &str,
    authorization: Option<&str>,
    body: &Value,
) -> std::result::Result<Value, Failure> {
    let mut request = agent.post(url).header("content-type", "application/json");
    if let Some(value) = authorization {
        request = request.header("authorization", value);
    }
    let sent = request.send(body.to_string());
    let mut response = sent.map_err(|e| match &e {
        e if http::is_connect_error(e) => Failure::Connect(e.to_string()),
        e if http::is_timeout(e) => Failure::Timeout(e.to_string()),
        e => Failure::Transport(e.to_string()),
    })?;
    let status = response.status().as_u16();
    if status == 429 || status >= 500 {
        let header = response
            .headers()
            .get("retry-after")
            .and_then(|v| v.to_str().ok());
        return Err(Failure::Transient {
            status,
            retry_after: retry_after(header),
        });
    }
    if !(200..300).contains(&status) {
        return Err(Failure::Status(status));
    }
    let text = response
        .body_mut()
        .with_config()
        .limit(MAX_REPLY)
        .read_to_vec()
        .map_err(|e| {
            if http::is_timeout(&e) {
                Failure::Timeout(e.to_string())
            } else {
                Failure::Transport(e.to_string())
            }
        })?;
    serde_json::from_slice(&text).map_err(|e| Failure::Reply(e.to_string()))
}

fn vector(value: &Value) -> Option<Vec<f32>> {
    value
        .as_array()?
        .iter()
        .map(|x| x.as_f64().map(|x| x as f32))
        .collect()
}

pub struct RemoteEmbedder {
    provider: Provider,
    settings: EmbeddingSettings,
    identity: EmbeddingIdentity,
    endpoint: Endpoint,
    agent: Agent,
}

impl RemoteEmbedder {
    pub fn new(settings: EmbeddingSettings) -> Result<Self> {
        let name = settings.provider.to_lowercase();
        let provider = match name.as_str() {
            "ollama" => Provider::Ollama,
            "openai" => Provider::OpenAi,
            _ => {
                return Err(EmbedError::new(
                    Kind::Config,
                    format!(
                        "Unknown embedding provider: '{}'. Supported: none, onnx, ollama, openai",
                        settings.provider
                    ),
                ));
            }
        };
        let endpoint = Endpoint::embedding(&name, &settings.base_url)?;
        let timeouts = Timeouts {
            connect: Duration::from_secs(60),
            read: Duration::from_secs(60),
        };
        let agent = http::agent(&endpoint.scheme, &endpoint.host, &timeouts)
            .map_err(EmbedError::embedding)?;
        let identity = identity::identity(&settings)?;
        Ok(Self {
            provider,
            settings,
            identity,
            endpoint,
            agent,
        })
    }

    fn attempt(&self, batch: &[&str]) -> std::result::Result<Vec<Vec<f32>>, Failure> {
        let model = &self.settings.model;
        if self.provider == Provider::Ollama {
            let body = json!({"model": model, "input": batch});
            let reply = post(&self.agent, &self.endpoint.url("/api/embed"), None, &body)?;
            let rows = reply
                .get("embeddings")
                .and_then(Value::as_array)
                .ok_or_else(|| {
                    Failure::Reply(
                        "Ollama API returned unexpected response (missing 'embeddings' key)".into(),
                    )
                })?;
            if rows.len() != batch.len() {
                return Err(Failure::Reply(format!(
                    "Ollama returned {} embeddings for {} inputs (model='{model}'); refusing to truncate.",
                    rows.len(),
                    batch.len()
                )));
            }
            return rows
                .iter()
                .map(vector)
                .collect::<Option<_>>()
                .ok_or_else(|| {
                    Failure::Reply(
                        "Ollama returned an embedding that is not a list of numbers".into(),
                    )
                });
        }
        let key = &self.settings.api_key;
        let authorization = if key.is_empty() {
            None
        } else {
            Some(bearer(key).map_err(Failure::Transport)?)
        };
        let body = json!({"input": batch, "model": model});
        let reply = post(
            &self.agent,
            &self.endpoint.url("/v1/embeddings"),
            authorization.as_deref(),
            &body,
        )?;
        let data = reply
            .get("data")
            .and_then(Value::as_array)
            .ok_or_else(|| Failure::Reply("OpenAI endpoint returned no 'data' list".into()))?;
        if data.len() != batch.len() {
            return Err(Failure::Reply(format!(
                "OpenAI endpoint returned {} embeddings for {} inputs (model='{model}'); refusing to truncate.",
                data.len(),
                batch.len()
            )));
        }
        let misaligned = || {
            Failure::Reply(format!(
                "OpenAI endpoint returned malformed embedding indices for {} inputs (model='{model}'); \
                 refusing a misaligned result.",
                batch.len()
            ))
        };
        let mut rows: Vec<Option<Vec<f32>>> = vec![None; batch.len()];
        for item in data {
            let index = item
                .get("index")
                .and_then(Value::as_u64)
                .ok_or_else(misaligned)?;
            let slot = rows
                .get_mut(index as usize)
                .filter(|s| s.is_none())
                .ok_or_else(misaligned)?;
            let embedding = item.get("embedding").and_then(vector);
            *slot = Some(embedding.ok_or_else(|| {
                Failure::Reply(
                    "OpenAI endpoint returned an embedding that is not a list of numbers".into(),
                )
            })?);
        }
        rows.into_iter()
            .collect::<Option<_>>()
            .ok_or_else(misaligned)
    }

    /// `with_retry`: waits 1, 2, 4 seconds, or longer when the server asks for it.
    fn batch(&self, batch: &[&str], stop: &AtomicBool) -> Result<Vec<Vec<f32>>> {
        let attempts = if self.provider == Provider::Ollama {
            3
        } else {
            4
        };
        let mut attempt = 1;
        loop {
            let failure = match self.attempt(batch) {
                Ok(rows) => return Ok(rows),
                Err(failure) => failure,
            };
            let asked = match &failure {
                Failure::Transient { retry_after, .. } => *retry_after,
                Failure::Connect(_) | Failure::Timeout(_) => None,
                _ => return Err(self.describe(&failure)),
            };
            if attempt == attempts || stop.load(Ordering::SeqCst) {
                return Err(self.describe(&failure));
            }
            let delay = f64::from(1u32 << (attempt - 1)).max(asked.unwrap_or(0.0));
            warn(&format!(
                "Retry {attempt}/{attempts} for _embed_batch_with_retry after {delay:.1}s: {}",
                self.reason(&failure)
            ));
            std::thread::sleep(
                Duration::try_from_secs_f64(delay).unwrap_or(Duration::from_secs(16)),
            );
            attempt += 1;
        }
    }

    fn reason(&self, failure: &Failure) -> String {
        match failure {
            Failure::Connect(e)
            | Failure::Timeout(e)
            | Failure::Transport(e)
            | Failure::Reply(e) => e.clone(),
            Failure::Status(status) => status_text(*status, &self.endpoint.origin()),
            Failure::Transient {
                status,
                retry_after,
            } => match (self.provider, status) {
                (Provider::Ollama, _) => format!("Ollama returned transient HTTP {status}"),
                (Provider::OpenAi, 429) => format!(
                    "Rate limited (retry_after={})",
                    retry_after.map_or("None".into(), |s| format!("{s:?}"))
                ),
                (Provider::OpenAi, _) => format!("OpenAI returned transient HTTP {status}"),
            },
        }
    }

    fn describe(&self, failure: &Failure) -> EmbedError {
        let model = &self.settings.model;
        let reason = self.reason(failure);
        let retryable = |message: String, public: String| {
            EmbedError::new(Kind::Retryable, message).with_public(public)
        };
        match (self.provider, failure) {
            (_, Failure::Reply(e)) => EmbedError::embedding(e.clone()),
            (Provider::Ollama, Failure::Connect(_)) => retryable(
                format!(
                    "Cannot connect to Ollama at {}. Please verify 'ollama serve' is running. Error: {reason}",
                    self.endpoint.origin()
                ),
                "Cannot connect to Ollama. Please verify 'ollama serve' is running \
                 and embedding.base_url points at it."
                    .into(),
            ),
            (Provider::Ollama, Failure::Timeout(_)) => {
                let public =
                    format!("Ollama embedding request timed out. The model '{model}' may still be loading.");
                retryable(format!("{public} Error: {reason}"), public)
            }
            (Provider::Ollama, Failure::Transient { .. }) => {
                let public = format!(
                    "Ollama kept returning a transient HTTP error after retries. \
                     The model '{model}' may still be loading."
                );
                retryable(format!("{public} Error: {reason}"), public)
            }
            (Provider::Ollama, Failure::Status(404)) => EmbedError::vetted(
                Kind::Embedding,
                format!("Model '{model}' not found in Ollama. Run 'ollama pull {model}' to download it."),
            ),
            (Provider::Ollama, Failure::Status(_)) => {
                EmbedError::embedding(format!("Ollama embedding failed: {reason}"))
            }
            (Provider::Ollama, Failure::Transport(_)) => {
                EmbedError::new(Kind::Retryable, format!("Ollama embedding transport failed: {reason}"))
            }
            (Provider::OpenAi, Failure::Connect(_)) => retryable(
                format!(
                    "Cannot connect to OpenAI API. Check your network connection and base_url. Error: {reason}"
                ),
                "Cannot connect to OpenAI API. Check your network connection and embedding.base_url.".into(),
            ),
            (Provider::OpenAi, Failure::Timeout(_)) => {
                let public = "OpenAI embedding request timed out. The API may be overloaded.";
                retryable(format!("{public} Error: {reason}"), public.into())
            }
            (Provider::OpenAi, Failure::Transient { status: 429, .. }) => {
                let text = "OpenAI API rate limit exceeded after retries. \
                            Please wait before retrying or upgrade your plan.";
                retryable(text.into(), text.into())
            }
            (Provider::OpenAi, Failure::Transient { .. }) => retryable(
                format!("OpenAI kept returning a transient HTTP error after retries: {reason}"),
                "OpenAI kept returning a transient HTTP error after retries.".into(),
            ),
            (Provider::OpenAi, Failure::Status(401)) => EmbedError::vetted(
                Kind::Embedding,
                "OpenAI API authentication failed. Verify your API key is valid and set correctly.",
            ),
            (Provider::OpenAi, Failure::Status(_)) => {
                EmbedError::embedding(format!("OpenAI embedding request failed: {reason}"))
            }
            (Provider::OpenAi, Failure::Transport(_)) => {
                EmbedError::new(Kind::Retryable, format!("OpenAI embedding transport failed: {reason}"))
            }
        }
    }

    fn embed(&self, texts: &[&str]) -> Result<Vec<Vec<f32>>> {
        let name = if self.provider == Provider::Ollama {
            "ollama"
        } else {
            "openai"
        };
        self.endpoint
            .announce("embedding", name, "note text and search queries");
        let batches: Vec<&[&str]> = texts.chunks(self.settings.batch_size.max(1)).collect();
        let results: Vec<Mutex<Option<Rows>>> = batches.iter().map(|_| Mutex::new(None)).collect();
        let next = AtomicUsize::new(0);
        let stop = AtomicBool::new(false);
        let work = || {
            while !stop.load(Ordering::SeqCst) {
                let index = next.fetch_add(1, Ordering::SeqCst);
                let Some(batch) = batches.get(index) else {
                    return;
                };
                let result = self.batch(batch, &stop);
                if result.is_err() {
                    stop.store(true, Ordering::SeqCst);
                }
                if let Ok(mut slot) = results[index].lock() {
                    *slot = Some(result);
                }
            }
        };
        if batches.len() <= 1 {
            work();
        } else {
            std::thread::scope(|scope| {
                for _ in 0..self.settings.max_concurrent_batches.clamp(1, batches.len()) {
                    scope.spawn(work);
                }
            });
        }
        let results: Vec<_> = results
            .into_iter()
            .map(|slot| slot.into_inner().ok().flatten())
            .collect();
        // A failure leaves batches that never ran, so it is looked for first.
        if let Some(error) = results.iter().find_map(|r| r.as_ref()?.as_ref().err()) {
            return Err(error.clone());
        }
        let mut out = Vec::with_capacity(texts.len());
        for result in results {
            out.extend(
                result.ok_or_else(|| EmbedError::embedding("an embedding batch did not run"))??,
            );
        }
        Ok(out)
    }

    fn one(&self, text: &str, what: &str) -> Result<Vec<f32>> {
        if py::strip(text).is_empty() {
            let what = if what == "query" { "Query" } else { "Probe" };
            return Err(EmbedError::vetted(
                Kind::Embedding,
                format!("{what} text cannot be empty"),
            ));
        }
        self.embed(&[text])?.into_iter().next().ok_or_else(|| {
            EmbedError::vetted(
                Kind::Embedding,
                format!("No embeddings returned for {what}"),
            )
        })
    }
}

impl Embedder for RemoteEmbedder {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.identity
    }

    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        Ok(self.one(text, "query")?)
    }

    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        let texts: Vec<&str> = texts.iter().map(String::as_str).collect();
        Ok(self.embed(&texts)?)
    }

    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        Ok(self.one(text, "probe")?)
    }
}

pub struct CohereReranker {
    settings: RerankSettings,
    endpoint: Endpoint,
    agent: Agent,
}

impl CohereReranker {
    pub fn new(settings: RerankSettings) -> Result<Self> {
        Self::at(settings, COHERE)
    }

    fn at(settings: RerankSettings, url: &str) -> Result<Self> {
        let endpoint = Endpoint::parse(url)?;
        let timeouts = Timeouts {
            connect: Duration::from_secs(30),
            read: Duration::from_secs(30),
        };
        let agent = http::agent(&endpoint.scheme, &endpoint.host, &timeouts)
            .map_err(EmbedError::embedding)?;
        Ok(Self {
            settings,
            endpoint,
            agent,
        })
    }

    fn ask(
        &self,
        query: &str,
        results: &[SearchResult],
        top_k: usize,
    ) -> std::result::Result<Value, String> {
        let documents: Vec<&str> = results.iter().map(|r| r.chunk.content.as_str()).collect();
        let body = json!({
            "model": self.settings.model,
            "query": query,
            "documents": documents,
            "top_n": top_k.min(documents.len()),
        });
        let authorization = bearer(&self.settings.api_key)?;
        post(
            &self.agent,
            &self.endpoint.url("/v1/rerank"),
            Some(&authorization),
            &body,
        )
        .map_err(|e| match e {
            Failure::Connect(e)
            | Failure::Timeout(e)
            | Failure::Transport(e)
            | Failure::Reply(e) => e,
            Failure::Transient { status, .. } | Failure::Status(status) => {
                status_text(status, &self.endpoint.origin())
            }
        })
    }
}

impl Reranker for CohereReranker {
    fn rerank(
        &self,
        query: &str,
        results: &[SearchResult],
        top_k: usize,
    ) -> anyhow::Result<Vec<SearchResult>> {
        if results.is_empty() {
            return Ok(Vec::new());
        }
        self.endpoint.announce(
            "rerank",
            "cohere",
            "search queries and the text of candidate results",
        );
        let reply = match self.ask(query, results, top_k) {
            Ok(reply) => reply,
            Err(e) => {
                warn(&format!(
                    "Cohere rerank failed, returning original order: {e}"
                ));
                return Ok(results.iter().take(top_k).cloned().collect());
            }
        };
        let malformed =
            || EmbedError::embedding("Cohere returned a result that names no candidate");
        let items = reply
            .get("results")
            .and_then(Value::as_array)
            .map_or(&[][..], Vec::as_slice);
        items
            .iter()
            .take(top_k)
            .enumerate()
            .map(|(i, item)| {
                let index = item
                    .get("index")
                    .and_then(Value::as_u64)
                    .ok_or_else(malformed)?;
                let result = results.get(index as usize).ok_or_else(malformed)?;
                let score = item
                    .get("relevance_score")
                    .and_then(Value::as_f64)
                    .ok_or_else(malformed)?;
                Ok(SearchResult {
                    chunk: result.chunk.clone(),
                    score,
                    rank: i + 1,
                    source: "reranked",
                    context: None,
                    via_session_summary: false,
                })
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::TcpListener;

    /// Answers one canned response per connection and returns the request bodies.
    fn server(replies: Vec<(u16, String)>) -> (String, std::thread::JoinHandle<Vec<String>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let handle = std::thread::spawn(move || {
            let mut seen = Vec::new();
            for (status, body) in replies {
                let (stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(stream);
                let (mut length, mut head) = (0, String::new());
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    if line.trim().is_empty() {
                        break;
                    }
                    if let Some(value) = line.to_lowercase().strip_prefix("content-length:") {
                        length = value.trim().parse().unwrap();
                    }
                    head += &line;
                }
                let mut body_in = vec![0; length];
                reader.read_exact(&mut body_in).unwrap();
                seen.push(head + &String::from_utf8(body_in).unwrap());
                write!(
                    reader.get_mut(),
                    "HTTP/1.1 {status} X\r\ncontent-length: {}\r\nretry-after: 0\r\nconnection: close\r\n\r\n{body}",
                    body.len()
                )
                .unwrap();
            }
            seen
        });
        (url, handle)
    }

    fn settings(provider: &str, base_url: &str) -> EmbeddingSettings {
        EmbeddingSettings {
            provider: provider.into(),
            model: "m".into(),
            dimension: 2,
            base_url: base_url.into(),
            api_key: "k".into(),
            ..Default::default()
        }
    }

    #[test]
    fn openai_rows_are_put_in_input_order() {
        let body = r#"{"data":[{"index":1,"embedding":[3,4]},{"index":0,"embedding":[0.1,2]}]}"#;
        let (url, handle) = server(vec![(200, body.into())]);
        let embedder = RemoteEmbedder::new(settings("openai", &format!("{url}/v1"))).unwrap();
        let rows = embedder.embed_documents(&["a".into(), "b".into()]).unwrap();
        assert_eq!(rows, [[0.1, 2.0], [3.0, 4.0]]);
        let request = &handle.join().unwrap()[0];
        assert!(request.starts_with("POST /v1/embeddings "), "{request}");
        assert!(
            request.contains("Bearer k") && request.contains(r#""input":["a","b"]"#),
            "{request}"
        );
    }

    #[test]
    fn a_short_or_misaligned_reply_is_refused() {
        for body in [
            r#"{"data":[]}"#,
            r#"{"data":[{"index":3,"embedding":[1,2]}]}"#,
        ] {
            let (url, handle) = server(vec![(200, body.into())]);
            let error = RemoteEmbedder::new(settings("openai", &url))
                .unwrap()
                .embed_query("a")
                .unwrap_err();
            assert_eq!(
                error.downcast_ref::<EmbedError>().unwrap().kind,
                Kind::Embedding
            );
            handle.join().unwrap();
        }
    }

    #[test]
    fn a_missing_ollama_model_says_how_to_get_it() {
        let (url, handle) = server(vec![(404, "{}".into())]);
        let error = RemoteEmbedder::new(settings("ollama", &url))
            .unwrap()
            .embed_query("a")
            .unwrap_err();
        let error = error.downcast_ref::<EmbedError>().unwrap();
        assert_eq!(
            error.leg_text(),
            "Model 'm' not found in Ollama. Run 'ollama pull m' to download it."
        );
        handle.join().unwrap();
    }

    #[test]
    fn a_loading_model_is_tried_again() {
        let ok = r#"{"embeddings":[[1,2]]}"#;
        let (url, handle) = server(vec![(503, String::new()), (200, ok.into())]);
        assert_eq!(
            RemoteEmbedder::new(settings("ollama", &url))
                .unwrap()
                .embed_query("a")
                .unwrap(),
            [1.0, 2.0]
        );
        assert_eq!(handle.join().unwrap().len(), 2);
    }

    #[test]
    fn cohere_failures_keep_the_order() {
        let result = SearchResult {
            chunk: Default::default(),
            score: 0.5,
            rank: 1,
            source: "fused",
            context: None,
            via_session_summary: false,
        };
        let (url, handle) = server(vec![(401, String::new())]);
        let reranker = CohereReranker::at(RerankSettings::default(), &url).unwrap();
        let kept = reranker.rerank("q", std::slice::from_ref(&result), 5);
        // An empty key cannot form a header, so nothing was sent.
        assert_eq!(kept.unwrap(), std::slice::from_ref(&result));
        let settings = RerankSettings {
            api_key: "k".into(),
            ..Default::default()
        };
        let reranker = CohereReranker::at(settings, &url).unwrap();
        assert_eq!(
            reranker
                .rerank("q", std::slice::from_ref(&result), 5)
                .unwrap(),
            [result]
        );
        handle.join().unwrap();
    }

    #[test]
    fn retry_after_reads_seconds_and_dates() {
        assert_eq!(retry_after(Some("2.5")), Some(2.5));
        assert_eq!(
            retry_after(Some("Sun, 06 Nov 1994 08:49:37 GMT")),
            Some(0.0)
        );
        assert_eq!(
            http_date("Sun, 06 Nov 1994 08:49:37 GMT"),
            Some(784_111_777.0)
        );
        assert_eq!(retry_after(Some("soon")), None);
    }
}
