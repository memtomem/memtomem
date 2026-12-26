//! Filesystem calls that a dead mount can block, each with a time limit.

use crate::lock;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Sender, channel};
use std::sync::{Arc, Mutex};
use std::time::Duration;

type Job = Box<dyn FnOnce() + Send>;

/// Runs calls on one lasting thread. A call that outlives its limit keeps that thread, and the
/// next call gets a new one, until `limit` threads are stuck.
pub struct Prober {
    limit: usize,
    worker: Mutex<Option<Sender<Job>>>,
    stuck: Mutex<Vec<(String, Arc<AtomicBool>)>>,
}

impl Prober {
    pub fn new(limit: usize) -> Self {
        Self {
            limit,
            worker: Mutex::new(None),
            stuck: Mutex::new(Vec::new()),
        }
    }

    /// Calls that have not come back yet.
    pub fn stuck(&self) -> usize {
        let mut stuck = lock(&self.stuck);
        stuck.retain(|(_, done)| !done.load(Ordering::SeqCst));
        stuck.len()
    }

    /// `f()`, or `None` when it takes too long, when an earlier call for `key` is still stuck,
    /// and when no further thread may start.
    pub fn run<T: Send + 'static>(
        &self,
        key: &str,
        wait: Duration,
        f: impl FnOnce() -> T + Send + 'static,
    ) -> Option<T> {
        if self.stuck() >= self.limit || lock(&self.stuck).iter().any(|(k, _)| k == key) {
            return None;
        }
        let done = Arc::new(AtomicBool::new(false));
        let finished = done.clone();
        let (answer, answered) = channel();
        let job: Job = Box::new(move || {
            let value = f();
            finished.store(true, Ordering::SeqCst);
            let _ = answer.send(value);
        });
        let mut worker = lock(&self.worker);
        let sender = match worker.as_ref() {
            Some(sender) => sender.clone(),
            None => {
                let (sender, jobs) = channel::<Job>();
                std::thread::Builder::new()
                    .name("mm-watch-probe".into())
                    .stack_size(256 * 1024)
                    .spawn(move || jobs.into_iter().for_each(|job| job()))
                    .ok()?;
                worker.insert(sender).clone()
            }
        };
        if sender.send(job).is_err() {
            *worker = None;
            return None;
        }
        let answer = answered.recv_timeout(wait).ok();
        if answer.is_none() {
            // The thread ends once the stuck call returns.
            *worker = None;
            lock(&self.stuck).push((key.to_owned(), done));
        }
        answer
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_stuck_call_costs_one_wait_and_never_more_threads_than_the_limit() {
        let prober = Prober::new(2);
        let short = Duration::from_millis(20);
        let long = Duration::from_secs(60);
        let (release, held) = channel::<()>();
        let held = Arc::new(Mutex::new(held));
        let block = |held: &Arc<Mutex<std::sync::mpsc::Receiver<()>>>| {
            let held = held.clone();
            move || {
                let _ = lock(&held).recv();
            }
        };
        assert_eq!(prober.run("a", short, block(&held)), None);
        assert_eq!(prober.run("a", long, || ()), None);
        assert_eq!(prober.run("b", long, || 7), Some(7));
        assert_eq!(prober.run("c", short, block(&held)), None);
        assert_eq!(prober.run("d", long, || 7), None);
        drop(release);
        while prober.stuck() > 0 {
            std::thread::yield_now();
        }
        assert_eq!(prober.run("a", long, || 7), Some(7));
    }
}
