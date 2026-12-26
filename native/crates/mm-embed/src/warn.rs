//! Where warnings go. A process with no logging configured prints Python's to stderr as they are.

use std::cell::RefCell;
use std::sync::RwLock;

type Sink = Box<dyn Fn(&str) + Send + Sync>;

static SINK: RwLock<Option<Sink>> = RwLock::new(None);

thread_local! {
    static CAPTURED: RefCell<Option<Vec<String>>> = const { RefCell::new(None) };
}

/// Replaces the default, which writes one line to stderr.
pub fn set_sink(sink: impl Fn(&str) + Send + Sync + 'static) {
    if let Ok(mut slot) = SINK.write() {
        *slot = Some(Box::new(sink));
    }
}

pub fn warn(message: &str) {
    let kept = CAPTURED.with_borrow_mut(|captured| {
        captured
            .as_mut()
            .map(|list| list.push(message.to_owned()))
            .is_some()
    });
    if kept {
        return;
    }
    match SINK.read().as_deref() {
        Ok(Some(sink)) => sink(message),
        _ => eprintln!("{message}"),
    }
}

/// Runs `work` and returns the warnings it gave on this thread, for another process to show.
pub(crate) fn capture<T>(work: impl FnOnce() -> T) -> (T, Vec<String>) {
    CAPTURED.set(Some(Vec::new()));
    let value = work();
    (value, CAPTURED.take().unwrap_or_default())
}
