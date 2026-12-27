//! Finding, starting and asking the resident process.

use super::wire::{self, Reply, Request, Status};
use super::{Files, Launch, Spec, sys};
use crate::config::{EmbeddingSettings, RerankSettings, ResidentOptions};
use crate::download::Progress;
use crate::error::{EmbedError, Kind, Result};
use crate::identity;
use crate::local::{LocalEmbedder, LocalScorer, Scorer};
use crate::warn::warn;
use mm_core::embed::{Embedder, EmbeddingIdentity};
use mm_core::py;
use std::io::{self, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

/// A live process says something every second.
const SILENCE: Duration = Duration::from_secs(30);
/// From start to answering; the model loads after that.
const START: Duration = Duration::from_secs(20);
/// A process may exit between our finding and asking it.
const ATTEMPTS: u32 = 3;

pub struct Client {
    spec: Spec,
    files: Files,
    options: ResidentOptions,
    progress: Box<Progress>,
}

enum Failure {
    /// No process could be reached or started; the caller can do the work itself.
    Unavailable(io::Error),
    Answered(EmbedError),
}

impl Client {
    fn new(spec: Spec, options: ResidentOptions, progress: Box<Progress>) -> io::Result<Self> {
        let dir = match &options.runtime_dir {
            Some(dir) => dir.clone(),
            None => sys::runtime_dir()?,
        };
        Ok(Self {
            files: Files::new(&dir, &spec),
            spec,
            options,
            progress,
        })
    }

    /// The process for an embedding model, for `status` and `stop`.
    pub fn embedding(settings: &EmbeddingSettings, options: ResidentOptions) -> Result<Self> {
        let spec = Spec::embedding(settings)?;
        Self::new(spec, options, Box::new(|_, _, _| {}))
            .map_err(|e| EmbedError::embedding(e.to_string()))
    }

    /// What the running process reports, or `None` when none runs.
    pub fn status(&self) -> Option<Status> {
        let mut stream = self.connect().ok()?;
        match self.exchange(&mut stream, &Request::Status) {
            Ok(Reply::Status(status)) => Some(status),
            _ => None,
        }
    }

    /// Asks a running process to finish its work and exit.
    pub fn stop(&self) -> bool {
        self.connect()
            .is_ok_and(|mut stream| self.exchange(&mut stream, &Request::Stop).is_ok())
    }

    /// Sends a running process something that is not about its model. `None` when none runs or it
    /// has no answer.
    pub fn other(&self, body: &[u8]) -> Option<Vec<u8>> {
        let mut stream = self.connect().ok()?;
        match self.exchange(&mut stream, &Request::Other(body.to_vec())) {
            Ok(Reply::Other(answer)) if !answer.is_empty() => Some(answer),
            _ => None,
        }
    }

    fn connect(&self) -> io::Result<sys::Stream> {
        sys::connect(&self.files.dir, &self.files.key)
    }

    /// Sends one request and returns the last message of the answer.
    fn exchange(&self, stream: &mut sys::Stream, request: &Request) -> io::Result<Reply> {
        stream.set_read_timeout(SILENCE)?;
        wire::send(stream, request)?;
        loop {
            match wire::hear(stream)? {
                Reply::Working(None) => {}
                Reply::Working(Some((name, have, total))) => (self.progress)(&name, have, total),
                Reply::Warning(text) => warn(&text),
                last => return Ok(last),
            }
        }
    }

    fn ask(&self, request: &Request) -> std::result::Result<Vec<Vec<f32>>, Failure> {
        let mut last = io::Error::other("no attempt was made");
        for _ in 0..ATTEMPTS {
            let mut stream = match self.connect() {
                Ok(stream) => stream,
                Err(_) => self.start().map_err(Failure::Unavailable)?,
            };
            match self.exchange(&mut stream, request) {
                Ok(Reply::Vectors(rows)) => return Ok(rows),
                Ok(Reply::Failed(e)) => return Err(Failure::Answered(e)),
                Ok(_) => last = io::Error::other("the embedding process sent an unexpected answer"),
                Err(e) if e.kind() == io::ErrorKind::InvalidData => {
                    last = e;
                    break;
                }
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
                    ) =>
                {
                    last = io::Error::other("the embedding process stopped answering");
                    break;
                }
                // It exited or was killed. The request changes nothing, so it is sent again.
                Err(e) => last = e,
            }
        }
        // Not retried in this process: what ended the other one, such as a lack of memory, would
        // end this one too.
        Err(Failure::Answered(EmbedError::embedding(format!(
            "ONNX embedding failed: the embedding process ended without an answer: {last} (log: {})",
            self.files.path("log").display()
        ))))
    }

    /// Starts the process unless another caller does, and returns a connection to it.
    fn start(&self) -> io::Result<sys::Stream> {
        sys::secure_dir(&self.files.dir)?;
        let starting = self.files.open_lock("start")?;
        starting.lock()?;
        if let Ok(stream) = self.connect() {
            return Ok(stream);
        }
        let log = sys::private_file()
            .create(true)
            .truncate(true)
            .write(true)
            .open(self.files.path("log"))?;
        let mut command = Command::new(&self.options.program);
        command
            .args(&self.options.args)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(log);
        for name in ["MEMTOMEM_FASTEMBED_CACHE", "FASTEMBED_CACHE_PATH"] {
            // A relative path would mean another directory there.
            if std::env::var_os(name).is_some_and(|v| !v.is_empty()) {
                command.env(name, &self.spec.cache_dir);
            }
        }
        sys::detach(&mut command);
        let mut child = command.spawn()?;
        let launch = Launch {
            spec: self.spec.clone(),
            runtime_dir: std::path::absolute(&self.files.dir)?,
            idle_seconds: self.options.idle_exit.as_secs().max(1),
        };
        if let Some(mut stdin) = child.stdin.take() {
            stdin.write_all(&serde_json::to_vec(&launch)?)?;
        }
        let begun = Instant::now();
        let outcome = loop {
            if let Ok(stream) = self.connect() {
                break Ok(stream);
            }
            if let Some(status) = child.try_wait()? {
                // One that found another process in its place exits with success.
                if !status.success() || begun.elapsed() > START {
                    break Err(self.did_not_start(&format!("{status}")));
                }
            } else if begun.elapsed() > START {
                let _ = child.kill();
                break Err(self.did_not_start("no answer"));
            }
            std::thread::sleep(Duration::from_millis(2));
        };
        // A long-lived caller must collect the exit status, or a zombie stays behind.
        std::thread::spawn(move || child.wait());
        outcome
    }

    fn did_not_start(&self, reason: &str) -> io::Error {
        let path = self.files.path("log");
        let log = std::fs::read_to_string(&path).unwrap_or_default();
        let line = log
            .lines()
            .rev()
            .find(|l| !l.trim().is_empty())
            .unwrap_or(reason);
        io::Error::other(format!(
            "the embedding process did not start: {line} (log: {})",
            path.display()
        ))
    }
}

/// Asks every process in `dir`, of any version, and returns the answers.
fn ask_all(dir: &Path, request: &Request) -> Vec<Reply> {
    let entries = std::fs::read_dir(dir).into_iter().flatten().flatten();
    let keys = entries.filter_map(|entry| {
        let name = entry.file_name().into_string().ok()?;
        name.strip_suffix(".lock").map(str::to_owned)
    });
    keys.filter_map(|key| {
        let mut stream = sys::connect(dir, &key).ok()?;
        stream.set_read_timeout(SILENCE).ok()?;
        wire::send(&mut stream, request).ok()?;
        wire::hear(&mut stream).ok()
    })
    .collect()
}

/// The running processes and the memory each one holds. `None` is the per-user directory.
pub fn running(dir: Option<&Path>) -> io::Result<Vec<Status>> {
    let dir = dir.map_or_else(sys::runtime_dir, |d| Ok(d.to_owned()))?;
    let status = |reply| {
        if let Reply::Status(status) = reply {
            Some(status)
        } else {
            None
        }
    };
    Ok(ask_all(&dir, &Request::Status)
        .into_iter()
        .filter_map(status)
        .collect())
}

/// Asks every process to finish and exit, for an upgrade or a removal. Returns how many agreed.
pub fn stop_all(dir: Option<&Path>) -> io::Result<usize> {
    let dir = dir.map_or_else(sys::runtime_dir, |d| Ok(d.to_owned()))?;
    Ok(ask_all(&dir, &Request::Stop).len())
}

/// An embedder whose model runs in the resident process, or here when none can run.
pub struct ResidentEmbedder {
    client: Client,
    settings: EmbeddingSettings,
    identity: EmbeddingIdentity,
    here: OnceLock<Result<LocalEmbedder>>,
}

fn blank(text: &str, what: &str) -> Result<()> {
    if py::strip(text).is_empty() {
        return Err(EmbedError::vetted(
            Kind::Embedding,
            format!("{what} text cannot be empty"),
        ));
    }
    Ok(())
}

impl ResidentEmbedder {
    pub fn new(
        settings: EmbeddingSettings,
        options: ResidentOptions,
        progress: Box<Progress>,
    ) -> Result<Self> {
        // Refuses unknown models and settings before a process is started for them.
        LocalEmbedder::new(settings.clone(), Box::new(|_, _, _| {}))?;
        let spec = Spec::embedding(&settings)?;
        let client = Client::new(spec, options, progress)
            .map_err(|e| EmbedError::embedding(e.to_string()))?;
        let identity = identity::identity(&settings)?;
        Ok(Self {
            client,
            settings,
            identity,
            here: OnceLock::new(),
        })
    }

    /// Starts the process and has it load the model, without waiting for either to be ready for a
    /// question. Nothing happens when one runs already, or when the model would be downloaded:
    /// that is for the first question to do, which can tell its user.
    pub fn prepare(&self) -> io::Result<()> {
        let here = LocalEmbedder::new(self.settings.clone(), Box::new(|_, _, _| {}));
        if !here.is_ok_and(|model| model.is_downloaded()) || self.client.connect().is_ok() {
            return Ok(());
        }
        let mut stream = self.client.start()?;
        self.client.exchange(&mut stream, &Request::Prepare)?;
        Ok(())
    }

    pub fn client(&self) -> &Client {
        &self.client
    }

    fn ask(
        &self,
        request: &Request,
        here: impl FnOnce(&LocalEmbedder) -> anyhow::Result<Vec<Vec<f32>>>,
    ) -> anyhow::Result<Vec<Vec<f32>>> {
        if self.here.get().is_none() {
            match self.client.ask(request) {
                Ok(rows) => return Ok(rows),
                Err(Failure::Answered(e)) => return Err(e.into()),
                Err(Failure::Unavailable(e)) => {
                    warn(&format!("The model is loaded in this process: {e}"));
                }
            }
        }
        let build = || LocalEmbedder::new(self.settings.clone(), Box::new(|_, _, _| {}));
        here(
            self.here
                .get_or_init(build)
                .as_ref()
                .map_err(Clone::clone)?,
        )
    }

    fn one(rows: Vec<Vec<f32>>, what: &str) -> anyhow::Result<Vec<f32>> {
        rows.into_iter().next().ok_or_else(|| {
            EmbedError::vetted(
                Kind::Embedding,
                format!("No embeddings returned for {what}"),
            )
            .into()
        })
    }
}

impl Embedder for ResidentEmbedder {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.identity
    }

    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        self.embed_query_by(text, None)
    }

    fn embed_query_by(&self, text: &str, deadline: Option<Instant>) -> anyhow::Result<Vec<f32>> {
        blank(text, "Query")?;
        let budget_ms =
            deadline.map(|at| at.saturating_duration_since(Instant::now()).as_millis() as u64);
        let request = Request::Query {
            text: text.to_owned(),
            budget_ms,
        };
        Self::one(
            self.ask(&request, |e| Ok(vec![e.embed_query_by(text, deadline)?]))?,
            "query",
        )
    }

    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        if texts.is_empty() {
            return Ok(Vec::new());
        }
        self.ask(
            &Request::Documents {
                texts: texts.to_vec(),
            },
            |e| e.embed_documents(texts),
        )
    }

    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        blank(text, "Probe")?;
        let request = Request::Probe {
            text: text.to_owned(),
        };
        Self::one(
            self.ask(&request, |e| Ok(vec![e.embed_probe(text)?]))?,
            "probe",
        )
    }
}

/// A cross-encoder in its own resident process, or here when none can run.
pub struct ResidentScorer {
    client: Client,
    settings: RerankSettings,
    here: OnceLock<Result<LocalScorer>>,
}

impl ResidentScorer {
    pub fn new(
        settings: RerankSettings,
        options: ResidentOptions,
        progress: Box<Progress>,
    ) -> Result<Self> {
        LocalScorer::new(&settings, Box::new(|_, _, _| {}))?;
        let spec = Spec::reranker(&settings)?;
        let client = Client::new(spec, options, progress)
            .map_err(|e| EmbedError::embedding(e.to_string()))?;
        Ok(Self {
            client,
            settings,
            here: OnceLock::new(),
        })
    }

    pub fn client(&self) -> &Client {
        &self.client
    }
}

impl Scorer for ResidentScorer {
    fn score(&self, query: &str, documents: &[&str]) -> Result<Vec<f32>> {
        if self.here.get().is_none() {
            let documents = documents.iter().map(|d| (*d).to_owned()).collect();
            match self.client.ask(&Request::Score {
                query: query.to_owned(),
                documents,
            }) {
                Ok(rows) => return Ok(rows.into_iter().flatten().collect()),
                Err(Failure::Answered(e)) => return Err(e),
                Err(Failure::Unavailable(e)) => {
                    warn(&format!("The model is loaded in this process: {e}"));
                }
            }
        }
        let build = || LocalScorer::new(&self.settings, Box::new(|_, _, _| {}));
        self.here
            .get_or_init(build)
            .as_ref()
            .map_err(Clone::clone)?
            .score(query, documents)
    }
}
