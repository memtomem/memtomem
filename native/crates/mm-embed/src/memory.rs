//! Returning freed memory to the system.

/// Loading reads the whole model file and then copies its weights. The allocator would keep the
/// freed half for a process that lives for hours and never needs it again.
pub fn release_freed() {
    #[cfg(target_os = "macos")]
    {
        unsafe extern "C" {
            fn malloc_zone_pressure_relief(zone: *mut std::ffi::c_void, goal: usize) -> usize;
        }
        // SAFETY: a null zone means all zones, and a goal of 0 means as much as possible.
        unsafe { malloc_zone_pressure_relief(std::ptr::null_mut(), 0) };
    }
    #[cfg(all(target_os = "linux", target_env = "gnu"))]
    // SAFETY: trims free blocks only.
    unsafe {
        libc::malloc_trim(0);
    }
}
