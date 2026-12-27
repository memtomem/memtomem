//! The local date and time.

#[cfg(unix)]
fn local() -> [i32; 6] {
    // SAFETY: both calls write only to the values given here.
    let time = unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut parts: libc::tm = std::mem::zeroed();
        libc::localtime_r(&now, &mut parts);
        parts
    };
    [
        time.tm_year + 1900,
        time.tm_mon + 1,
        time.tm_mday,
        time.tm_hour,
        time.tm_min,
        time.tm_sec,
    ]
}

#[cfg(windows)]
fn local() -> [i32; 6] {
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetLocalTime(time: *mut [u16; 8]);
    }
    let mut parts = [0u16; 8];
    // SAFETY: a SYSTEMTIME is these eight numbers.
    unsafe { GetLocalTime(&mut parts) };
    let [year, month, _, day, hour, minute, second, _] = parts.map(i32::from);
    [year, month, day, hour, minute, second]
}

/// `date.today().isoformat()`.
pub fn today() -> String {
    let [year, month, day, ..] = local();
    format!("{year:04}-{month:02}-{day:02}")
}

/// `time.strftime("%Y%m%d-%H%M%S")`.
pub fn stamp() -> String {
    let [year, month, day, hour, minute, second] = local();
    format!("{year:04}{month:02}{day:02}-{hour:02}{minute:02}{second:02}")
}
