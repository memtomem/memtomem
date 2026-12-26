//! Ctrl-C during a run. The first one ends the run between two writes, a second one the process.

use std::sync::atomic::AtomicBool;

static INTERRUPTED: AtomicBool = AtomicBool::new(false);

/// The flag a Ctrl-C sets from now on.
#[cfg(unix)]
pub fn watch() -> &'static AtomicBool {
    extern "C" fn note(_: libc::c_int) {
        INTERRUPTED.store(true, std::sync::atomic::Ordering::Relaxed);
    }
    let handler: extern "C" fn(libc::c_int) = note;
    // SAFETY: an all-zero `sigaction` is a valid value, and the handler only stores to an atomic,
    // which a signal handler may do.
    unsafe {
        let mut action: libc::sigaction = std::mem::zeroed();
        action.sa_sigaction = handler as libc::sighandler_t;
        action.sa_flags = libc::SA_RESTART | libc::SA_RESETHAND;
        libc::sigaction(libc::SIGINT, &action, std::ptr::null_mut());
    }
    &INTERRUPTED
}

/// Here a Ctrl-C ends the process, and the store undoes an open transaction.
#[cfg(windows)]
pub fn watch() -> &'static AtomicBool {
    &INTERRUPTED
}
