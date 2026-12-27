//! The resident process itself.

use super::wire::{self, Reply, Request, Status};
use super::{Files, Launch, Model, sys};
use crate::download::Progress;
use crate::error::{EmbedError, Kind};
use crate::local::{LocalEmbedder, LocalScorer, Scorer};
use crate::warn;
use mm_core::embed::Embedder;
use std::io;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

const TICK: Duration = Duration::from_secs(1);
/// How long a new process waits for one that is on its way out.
const HANDOVER: Duration = Duration::from_secs(20);
/// A caller sends its request at once.
const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);

enum Served {
    Embedder(Box<LocalEmbedder>),
    Scorer(Box<LocalScorer>),
    /// Settings that cannot work: every request gets this answer.
    Broken(EmbedError),
}

type Download = Arc<Mutex<Option<(String, u64, u64)>>>;

type Answer = (Result<Vec<Vec<f32>>, EmbedError>, Vec<String>);

struct Job {
    request: Request,
    /// Counted from the request's arrival, so waiting for a turn uses it up.
    deadline: Option<Instant>,
    reply: Sender<Answer>,
}

/// Two threads that last as long as the process, because the runtime keeps its working buffers
/// per calling thread. Bulk work has its own, so that a query can step in between two slices of it.
struct Lanes {
    single: Sender<Job>,
    bulk: Sender<Job>,
}

impl Lanes {
    fn start(state: &Arc<State>) -> io::Result<Self> {
        let lane = |name: &str| {
            let (sender, jobs) = mpsc::channel::<Job>();
            let state = state.clone();
            std::thread::Builder::new()
                .name(name.into())
                .spawn(move || {
                    for job in jobs {
                        let answer = warn::capture(|| state.work(job.request, job.deadline));
                        // The caller may be gone.
                        let _ = job.reply.send(answer);
                    }
                })?;
            io::Result::Ok(sender)
        };
        Ok(Self {
            single: lane("single")?,
            bulk: lane("bulk")?,
        })
    }

    fn submit(&self, request: Request) -> Receiver<Answer> {
        let (reply, answer) = mpsc::channel();
        let deadline = match &request {
            Request::Query {
                budget_ms: Some(ms),
                ..
            } => Some(Instant::now() + Duration::from_millis(*ms)),
            _ => None,
        };
        let lane = if matches!(request, Request::Documents { .. }) {
            &self.bulk
        } else {
            &self.single
        };
        // A lane that ended drops the job, and with it `reply`, which the receiver reports.
        let _ = lane.send(Job {
            request,
            deadline,
            reply,
        });
        answer
    }
}

/// Answers [`Request::Other`].
pub type Other = Box<dyn Fn(&[u8]) -> Vec<u8> + Send + Sync>;

struct State {
    served: Served,
    other: Other,
    download: Download,
    model: String,
    started: Instant,
    loaded: AtomicBool,
    requests: AtomicU64,
    active: AtomicUsize,
    last_use: Mutex<Instant>,
    stop: AtomicBool,
}

impl State {
    fn new(launch: &Launch, other: Other) -> Self {
        let download = Download::default();
        let seen = download.clone();
        let progress: Box<Progress> = Box::new(move |name, have, total| {
            *seen.lock().unwrap_or_else(PoisonError::into_inner) =
                Some((name.to_owned(), have, total));
        });
        let (served, model) = match &launch.spec.model {
            Model::Embedding { settings, .. } => (
                LocalEmbedder::new(settings.clone(), progress)
                    .map(|e| Served::Embedder(Box::new(e))),
                settings.model.clone(),
            ),
            Model::Reranker { settings } => (
                LocalScorer::new(settings, progress).map(|s| Served::Scorer(Box::new(s))),
                settings.model.clone(),
            ),
        };
        Self {
            served: served.unwrap_or_else(Served::Broken),
            other,
            download,
            model,
            started: Instant::now(),
            loaded: AtomicBool::new(false),
            requests: AtomicU64::new(0),
            active: AtomicUsize::new(0),
            last_use: Mutex::new(Instant::now()),
            stop: AtomicBool::new(false),
        }
    }

    fn touch(&self) {
        *self.last_use.lock().unwrap_or_else(PoisonError::into_inner) = Instant::now();
    }

    fn idle_for(&self) -> Duration {
        if self.active.load(Ordering::SeqCst) > 0 {
            return Duration::ZERO;
        }
        self.last_use
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .elapsed()
    }

    fn work(
        &self,
        request: Request,
        deadline: Option<Instant>,
    ) -> Result<Vec<Vec<f32>>, EmbedError> {
        let known = |e: anyhow::Error| {
            e.downcast::<EmbedError>()
                .unwrap_or_else(|e| EmbedError::embedding(e.to_string()))
        };
        let answer = match (&self.served, request) {
            (Served::Broken(e), _) => return Err(e.clone()),
            (Served::Embedder(embedder), Request::Query { text, .. }) => embedder
                .embed_query_by(&text, deadline)
                .map(|v| vec![v])
                .map_err(known)?,
            (Served::Embedder(embedder), Request::Probe { text }) => embedder
                .embed_probe(&text)
                .map(|v| vec![v])
                .map_err(known)?,
            (Served::Embedder(embedder), Request::Documents { texts }) => {
                embedder.embed_documents(&texts).map_err(known)?
            }
            (Served::Scorer(scorer), Request::Score { query, documents }) => {
                let documents: Vec<&str> = documents.iter().map(String::as_str).collect();
                vec![scorer.score(&query, &documents)?]
            }
            _ => {
                return Err(EmbedError::new(
                    Kind::Embedding,
                    "this process serves another kind of model",
                ));
            }
        };
        self.loaded.store(true, Ordering::SeqCst);
        Ok(answer)
    }

    fn status(&self) -> Status {
        Status {
            pid: std::process::id(),
            version: env!("CARGO_PKG_VERSION").into(),
            model: self.model.clone(),
            loaded: self.loaded.load(Ordering::SeqCst),
            resident_bytes: sys::resident_bytes(),
            uptime_seconds: self.started.elapsed().as_secs(),
            requests: self.requests.load(Ordering::SeqCst),
        }
    }

    fn serve(&self, lanes: &Lanes, mut stream: sys::Stream) -> io::Result<()> {
        stream.set_read_timeout(REQUEST_TIMEOUT)?;
        let request = wire::receive(&mut stream)?;
        match request {
            Request::Status => return wire::answer(&mut stream, &Reply::Status(self.status())),
            Request::Stop => {
                self.stop.store(true, Ordering::SeqCst);
                return wire::answer(&mut stream, &Reply::Vectors(Vec::new()));
            }
            Request::Prepare => {
                // Nobody waits for the answer, and a failure is met again by the first question.
                let text = "ready".to_owned();
                drop(lanes.submit(Request::Probe { text }));
                return wire::answer(&mut stream, &Reply::Vectors(Vec::new()));
            }
            Request::Other(body) => {
                return wire::answer(&mut stream, &Reply::Other((self.other)(&body)));
            }
            _ => {}
        }
        self.requests.fetch_add(1, Ordering::SeqCst);
        // This thread stays free to say that work goes on. A caller that went away is noticed
        // then; the inference cannot be interrupted.
        let receiver = lanes.submit(request);
        loop {
            match receiver.recv_timeout(TICK) {
                Ok((answer, warnings)) => {
                    for warning in warnings {
                        wire::answer(&mut stream, &Reply::Warning(warning))?;
                    }
                    let reply = answer.map_or_else(Reply::Failed, Reply::Vectors);
                    return wire::answer(&mut stream, &reply);
                }
                Err(RecvTimeoutError::Timeout) => {
                    let download = self
                        .download
                        .lock()
                        .unwrap_or_else(PoisonError::into_inner)
                        .clone();
                    let running = download.filter(|(_, have, total)| have < total);
                    wire::answer(&mut stream, &Reply::Working(running))?;
                }
                Err(RecvTimeoutError::Disconnected) => {
                    let e = EmbedError::embedding("the embedding request could not be answered");
                    return wire::answer(&mut stream, &Reply::Failed(e));
                }
            }
        }
    }
}

/// Takes the lifetime lock. `None` means that another process answers already.
fn become_owner(files: &Files) -> io::Result<Option<std::fs::File>> {
    let lock = files.open_lock("lock")?;
    let start = Instant::now();
    loop {
        match lock.try_lock() {
            Ok(()) => return Ok(Some(lock)),
            Err(std::fs::TryLockError::Error(e)) => return Err(e),
            Err(std::fs::TryLockError::WouldBlock) => {}
        }
        if sys::connect(&files.dir, &files.key).is_ok() {
            return Ok(None);
        }
        if start.elapsed() > HANDOVER {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "another process holds the lock and does not answer",
            ));
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn dispatch(state: &Arc<State>, lanes: &Arc<Lanes>, stream: sys::Stream) {
    state.active.fetch_add(1, Ordering::SeqCst);
    let (serving, lanes) = (state.clone(), lanes.clone());
    let spawned = std::thread::Builder::new().spawn(move || {
        // A caller that went away is not an error of ours.
        let _ = serving.serve(&lanes, stream);
        serving.touch();
        serving.active.fetch_sub(1, Ordering::SeqCst);
    });
    if spawned.is_err() {
        state.active.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Runs the process a [`super::Client`] started: reads its [`Launch`] from stdin, serves until it
/// has been idle long enough, and exits. `other` answers what [`super::Client::other`] asks.
pub fn serve_stdin(other: Other) -> io::Result<()> {
    let launch: Launch = serde_json::from_reader(io::stdin().lock())?;
    sys::secure_dir(&launch.runtime_dir)?;
    let files = Files::new(&launch.runtime_dir, &launch.spec);
    let Some(_owner) = become_owner(&files)? else {
        return Ok(());
    };
    let mut listener = sys::Listener::bind(&files.dir, &files.key)?;
    let state = Arc::new(State::new(&launch, other));
    let lanes = Arc::new(Lanes::start(&state)?);
    let idle = Duration::from_secs(launch.idle_seconds);
    while !state.stop.load(Ordering::SeqCst) && state.idle_for() < idle && listener.is_reachable() {
        if let Some(stream) = listener.accept(TICK.min(idle))? {
            dispatch(&state, &lanes, stream);
        }
    }
    listener.retire();
    // Callers that connected before the name went away are still answered.
    while let Some(stream) = listener.accept(Duration::ZERO)? {
        dispatch(&state, &lanes, stream);
    }
    while state.active.load(Ordering::SeqCst) > 0 {
        std::thread::sleep(Duration::from_millis(5));
    }
    // An inference whose caller left may still run; its memory goes with the process.
    std::process::exit(0)
}
